"""python -m scripts.sandbox_e2e.leakage [--profiles ...] [--paths ...] [--gate] [--out DIR]

Runs every leakage path under each profile (a fresh sandbox per profile), scans every durable destination for the
run's canaries and writes leakage-report.md / .json. Report-only: exit 0 unless --gate is given and a LEAK was found
(exit 1). Exit 3: refused as unsafe; 4: no profile could start."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ..config import HARNESS_WORKTREE, UnsafeConfig
from .paths import PATHS
from .runner import PROFILES, run_all, write_report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="sandbox_e2e.leakage", description=__doc__)
    ap.add_argument("--worktree", default=str(HARNESS_WORKTREE))
    ap.add_argument("--python", default=None)
    ap.add_argument("--profiles", default=",".join(PROFILES), help=f"comma list of {PROFILES}")
    ap.add_argument("--paths", default="", help="comma list (default all): " + ", ".join(n for n, _ in PATHS))
    ap.add_argument("--out", default=str(Path(__file__).resolve().parents[2] / "reports" / "content-protection"))
    ap.add_argument("--gate", action="store_true", help="exit 1 on a LEAK, a RAN_UNCONFIRMED path or an unlisted Standard absence")
    ap.add_argument("--pg-port", type=int, default=55440)
    ap.add_argument("--upstream-port", type=int, default=8795)
    ap.add_argument("--proxy-port", type=int, default=8790)
    ap.add_argument("--dashboard-port", type=int, default=8791)
    a = ap.parse_args(argv)
    profiles = [p for p in a.profiles.split(",") if p]
    bad = [p for p in profiles if p not in PROFILES]
    if bad:
        print(f"unknown profile(s) {bad}; available {PROFILES}", file=sys.stderr)
        return 2
    base = {"worktree": Path(a.worktree), "pg_port": a.pg_port, "upstream_port": a.upstream_port,
            "proxy_port": a.proxy_port, "dashboard_port": a.dashboard_port}
    if a.python:
        base["python"] = a.python
    only = [p for p in a.paths.split(",") if p] or None
    try:
        report = run_all(profiles, base, only)
    except UnsafeConfig as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 3
    md, js = write_report(report, Path(a.out))
    print(f"\nreport: {md}\n        {js}")
    leaks = 0
    for p, res in report["profiles"].items():
        if res.get("error"):
            print(f"  {p:14} ERROR {res['error']}")
            continue
        s = res["summary"]
        leaks += s["LEAK"]
        print(f"  {p:14} PASS {s['PASS']:3} LEAK {s['LEAK']:3} ABSENT {s['UNEXPECTED_ABSENCE']:3} "
              f"UNVERIFIED {s['UNVERIFIED']:3} paths skipped {s['SKIPPED_PATHS']} unconfirmed {s['UNCONFIRMED_PATHS']}")
    if all(res.get("error") for res in report["profiles"].values()):
        return 4
    from .matrix import gate_failures
    failures = gate_failures(report)
    for f in failures:
        print(f"  GATE: {f}")
    return 1 if (a.gate and failures) else 0


if __name__ == "__main__":
    sys.exit(main())
