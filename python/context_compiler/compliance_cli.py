"""`agentqila compliance list | scan | report`.

A thin wrapper: every verdict is Rust (`cc_compliance`, through `compliance_core`). `list` needs nothing. `scan` and `report` read
the install's evidence (the database named by `--dsn` or CC_METRICS_DSN when reachable, else the environment) and the instance
scope's stored attestations, and print the result; they do not store anything (the dashboard keeps scan history). A control whose
evidence cannot be read is "not assessed". Readiness against the controls we can check; not a certification or legal advice.
Exit 0 ok, 1 when the install has controls that are not compliant (with `--fail-on-gap`), 2 usage."""
from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, Optional

from context_compiler import compliance_core as cc
from context_compiler import compliance_evidence as evidence

SYSTEM_SCOPE = ("system", "", "", None)


def _open(dsn: Optional[str]) -> Optional[Any]:
    dsn = (dsn or os.environ.get("CC_METRICS_DSN") or "").strip()
    if not dsn:
        return None
    try:
        import psycopg
        return psycopg.connect(dsn)
    except Exception as e:  # noqa: BLE001
        print(f"compliance: the database could not be read ({type(e).__name__}); using the environment only", file=sys.stderr)
        return None


def _run(framework: str, dsn: Optional[str]) -> dict:
    conn = _open(dsn)
    atts: list = []
    try:
        if conn is not None:
            try:
                from context_compiler import compliance_store as store
                atts = store.attestations(conn, framework, SYSTEM_SCOPE)
            except Exception as e:  # noqa: BLE001
                print(f"compliance: attestations could not be read ({type(e).__name__})", file=sys.stderr)
                conn.rollback()
        ev = evidence.collect(conn, shared=False)
    finally:
        if conn is not None:
            conn.close()
    return cc.scan(framework, ev, atts, int(time.time()))


def _text(scan: dict, out) -> None:
    c = scan["counts"]
    out.write(f"{scan['name']} ({scan['version']}): readiness {scan['readiness_pct']}% of {c['applicable']} applicable controls\n")
    out.write(f"  compliant {c['compliant']}, attested {c['attested']}, needs attention {c['needs_attention']}, "
              f"not compliant {c['not_compliant']}, not assessed {c['not_assessed']}, not applicable {c['not_applicable']}\n")
    for ctl in scan["controls"]:
        out.write(f"  [{ctl['status']:<15}] {ctl['reference']:<22} {ctl['title']}\n")
    out.write(scan["disclaimer"] + "\n")


def compliance_cli(command: str, framework: str = "", as_json: bool = False, fmt: str = "text", dsn: Optional[str] = None,
                   fail_on_gap: bool = False, out=None) -> int:
    out = out or sys.stdout
    if command == "list":
        fw = cc.frameworks()
        if as_json:
            out.write(json.dumps(fw, indent=2) + "\n")
            return 0
        for f in fw["frameworks"]:
            tail = f"{f['controls']} controls ({f['automatic']} automatic, {f['manual']} manual)" if f["status"] == "available" else "coming"
            out.write(f"{f['id']:<10} {f['name']:<14} {tail}\n")
        out.write(fw["disclaimer"] + "\n")
        return 0
    if command not in ("scan", "report"):
        out.write(f"compliance: unknown command {command!r}\n")
        return 2
    known = {f["id"]: f for f in cc.frameworks()["frameworks"]}
    if framework not in known:
        out.write(f"compliance: unknown framework {framework!r}; choose one of {', '.join(known)}\n")
        return 2
    if known[framework]["status"] != "available":
        out.write(f"compliance: {known[framework]['name']} is coming; it cannot be scanned yet\n")
        return 2
    scan = _run(framework, dsn)
    if command == "report" and fmt == "csv":
        out.write(cc.csv(scan))
    elif as_json or (command == "report" and fmt == "json"):
        out.write(json.dumps(scan, indent=2) + "\n")
    else:
        _text(scan, out)
    return 1 if fail_on_gap and scan["counts"]["not_compliant"] else 0
