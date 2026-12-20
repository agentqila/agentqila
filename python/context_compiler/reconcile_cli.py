"""`agentqila reconcile import FILE --provider ...` and `reconcile report`.

Both talk to the metrics database directly (`--dsn` or CC_METRICS_DSN, like the `db` commands), so they need the
database's own credentials; the dashboard page and routes are the administrator-gated way in. The file is only read from
disk: nothing is fetched and nothing leaves this machine. All judgement is Rust's (`cc_trust`): this module prints.

Exit codes of `report`: 0 every row ok, 1 some row to review, 2 some row mismatched, 64 the request could not be answered.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

from context_compiler import catalog
from context_compiler import reconcile as rc

EXIT = {"ok": 0, "review": 1, "mismatch": 2}
FAIL = 64


def register(sub: Any) -> None:
    r = sub.add_parser("reconcile", help="compare a provider usage export with what was recorded (invoice reconciliation)")
    rsub = r.add_subparsers(dest="reconcile_command", required=True)
    providers = [p["id"] for p in rc.op("schema", {})["providers"]]
    i = rsub.add_parser("import", help="read a provider usage export file and store it (nothing is fetched)")
    i.add_argument("file", help="the export (CSV or JSON)")
    i.add_argument("--provider", required=True, choices=providers, help="whose export this is")
    i.add_argument("--dsn", default=None, help="the metrics database (default CC_METRICS_DSN)")
    i.add_argument("--json", action="store_true", help="print JSON")
    p = rsub.add_parser("report", help="compare an import with the recorded totals, per day and per model")
    p.add_argument("--import", dest="import_id", default=None, help="an import id (default: the latest)")
    p.add_argument("--dsn", default=None, help="the metrics database (default CC_METRICS_DSN)")
    p.add_argument("--json", action="store_true", help="print JSON")
    p.add_argument("--all", action="store_true", help="print every row, not only those to review")


def _connect(dsn: Optional[str]):
    dsn = dsn or os.environ.get("CC_METRICS_DSN", "")
    if not dsn:
        print("a database DSN is needed: --dsn or CC_METRICS_DSN", file=sys.stderr)
        return None
    import psycopg
    return psycopg.connect(dsn)


def _num(x: Any) -> str:
    return f"{int(x):,}"


def render(rep: dict, show_all: bool = False) -> str:
    imp, th = rep["import"], rep["thresholds"]
    out = [f"Import {imp['import_id']}  {imp['provider']}  {imp['file_name']}  {imp['period_start']} .. {imp['period_end']}",
           f"Thresholds: ok <= {th['ok_pct']:g}%, review <= {th['review_pct']:g}%, above that mismatch",
           f"Overall: {rep['overall'].upper()}   (ok {rep['counts']['ok']}, review {rep['counts']['review']}, mismatch {rep['counts']['mismatch']})"]
    if rep.get("ignored_recorded_rows"):
        out.append(f"Left out: {rep['ignored_recorded_rows']} recorded rows outside the invoice's period")
    if rep.get("other_provider_rows"):
        out.append(f"Left out: {rep['other_provider_rows']} recorded rows of other providers' models")
    t = rep["totals"]
    if rep["compared"]["tokens"]:
        out.append(f"Tokens: invoice {_num(t['theirs_tokens'])}, recorded {_num(t['ours_tokens'])}, difference {t['diff_tokens']:+,} ({t['pct_tokens']:g}%) {t['tokens_status']}")
    if rep["compared"]["cost"]:
        out.append(f"Cost:   invoice ${t['theirs_cost_usd']:,.2f}, recorded ${t['ours_cost_usd']:,.2f}, difference ${t['diff_cost_usd']:+,.2f} ({t['pct_cost']:g}%) {t['cost_status']}")
    rows = [r for r in rep["rows"] if show_all or r["status"] != "ok"]
    if rows:
        out.append("")
        out.append(f"{'status':9} {'day':10}  {'model':34} {'invoice':>14} {'recorded':>14} {'diff':>11} {'%':>8}")
        for r in rows:
            if rep["compared"]["tokens"]:
                out.append(f"{r['status']:9} {r['day']:10}  {r['model'][:34]:34} {_num(r['theirs_tokens']):>14} {_num(r['ours_tokens']):>14} "
                           f"{r['diff_tokens']:>+11,} {r['pct_tokens']:>7g}%  {r['presence'] if r['presence'] != 'both' else ''}")
            else:
                out.append(f"{r['status']:9} {r['day']:10}  {r['model'][:34]:34} ${r['theirs_cost_usd']:>13,.2f} ${r['ours_cost_usd']:>13,.2f} "
                           f"{r['diff_cost_usd']:>+11,.2f} {r['pct_cost']:>7g}%")
    return "\n".join(out)


def run(args: argparse.Namespace) -> int:
    conn = _connect(args.dsn)
    if conn is None:
        return FAIL
    try:
        with conn:
            if args.reconcile_command == "import":
                path = Path(args.file)
                try:
                    data = path.read_bytes()
                except OSError:
                    print("the file could not be read", file=sys.stderr)
                    return FAIL
                try:
                    out = rc.import_file(conn, catalog.ORG_DEFAULT, args.provider, path.name, data, "cli")
                except rc.ReconcileError as e:
                    print(f"refused: {e}", file=sys.stderr)
                    return FAIL
                conn.commit()
                skipped = f" ({out['rows_skipped']} file rows skipped)" if out["rows_skipped"] else ""
                print(json.dumps(out, indent=2) if args.json else
                      f"imported {out['import_id']}: {out['rows']} day-model rows, {out['period_start']} .. {out['period_end']}{skipped}")
                return 0
            import_id = args.import_id
            if not import_id:
                rows = rc.list_imports(conn, catalog.ORG_DEFAULT, 1)
                if not rows:
                    print("no import yet: agentqila reconcile import FILE --provider ...", file=sys.stderr)
                    return FAIL
                import_id = rows[0]["import_id"]
            try:
                rep = rc.report(conn, catalog.ORG_DEFAULT, import_id)
            except rc.ReconcileError as e:
                print(f"refused: {e}", file=sys.stderr)
                return FAIL
            conn.rollback()
            if rep is None:
                print("no such import", file=sys.stderr)
                return FAIL
            print(json.dumps(rep, indent=2) if args.json else render(rep, args.all))
            return EXIT[rep["overall"]]
    except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
        print(f"reconcile failed: {type(e).__name__}", file=sys.stderr)
        return FAIL
