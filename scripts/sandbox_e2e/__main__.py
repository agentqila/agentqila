"""CLI: python -m scripts.sandbox_e2e [--worktree PATH] [scenario ...]   (run from the harness worktree root)."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .config import HARNESS_WORKTREE, SandboxConfig, UnsafeConfig
from .harness import Sandbox
from .scenarios import available


def main(argv=None) -> int:
    scen = available()
    ap = argparse.ArgumentParser(prog="sandbox_e2e", description=__doc__)
    ap.add_argument("scenarios", nargs="*", help=f"scenario names or 'all' (available: {', '.join(scen)})")
    ap.add_argument("--worktree", default=str(HARNESS_WORKTREE), help="worktree under test (needs a built _core)")
    ap.add_argument("--python", default=None, help="interpreter for proxy/dashboard (default: repo venv)")
    ap.add_argument("--pg-port", type=int, default=55440)
    ap.add_argument("--upstream-port", type=int, default=8795)
    ap.add_argument("--proxy-port", type=int, default=8790)
    ap.add_argument("--dashboard-port", type=int, default=8791)
    ap.add_argument("--store-content", action="store_true", help="CC_PROXY_STORE_CONTENT=1 for the proxy")
    ap.add_argument("--keep-temp", action="store_true", help="keep the run dir (proxy/dashboard logs)")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--regression-only", action="store_true",
                    help="run only the scenarios without REQUIRES (the ones every worktree must pass)")
    a = ap.parse_args(argv)
    if a.list:
        for n, m in scen.items():
            req = getattr(m, "REQUIRES", None)
            print(f"{n:28} {m.DESCRIPTION}" + (f"  [REQUIRES {req}]" if req else ""))
        return 0
    names = list(scen) if (not a.scenarios or a.scenarios == ["all"]) else a.scenarios
    if a.regression_only:
        names = [n for n in names if n in scen and not getattr(scen[n], "REQUIRES", None)]
    unknown = [n for n in names if n not in scen]
    if unknown:
        print(f"unknown scenario(s): {unknown}; available: {list(scen)}", file=sys.stderr)
        return 2
    cfg = SandboxConfig(worktree=Path(a.worktree), pg_port=a.pg_port, upstream_port=a.upstream_port,
                        proxy_port=a.proxy_port, dashboard_port=a.dashboard_port, store_content=a.store_content,
                        keep_temp=a.keep_temp)
    if a.python:
        cfg.python = a.python
    results = {}
    try:
        with Sandbox(cfg) as sb:
            for n in names:
                print(f"\n=== {n} ===")
                checks = sb.run(scen[n])
                results[n] = checks
                for c in checks:
                    print(f"  [{c.status.upper():4}] {c.name}" + (f"\n         {c.detail}" if c.detail else ""))
            if a.keep_temp:
                print(f"\nrun dir kept: {cfg.work_dir}")
    except UnsafeConfig as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("interrupted; sandbox torn down", file=sys.stderr)
        return 130
    except RuntimeError as e:
        print(f"sandbox failed to start: {e}", file=sys.stderr)
        return 4
    print("\n=== summary ===")
    bad = 0
    for n, checks in results.items():
        fails = [c for c in checks if c.status == "fail"]
        skips = [c for c in checks if c.status == "skip"]
        verdict, note = checks.verdict, checks.note  # EXPECTED-FAIL does not fail the run (exit 0)
        bad += verdict == "FAIL"
        print(f"  {verdict:13} {n} ({len(checks) - len(fails) - len(skips)} pass, {len(fails)} fail, "
              f"{len(skips)} skip)" + (f"  {note}" if note else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
