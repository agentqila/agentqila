"""`agentqila judge ...`: judge definitions as files, checked offline.

    judge check FILE     validate an exported judge (format cc.judge/1) with the same Rust rules the dashboard uses
    judge fields         print the fixed sets a definition may use (kinds, check types, actions, models) as JSON

Both are offline: no database, no dashboard, no model call. Exit 0 valid, 2 refused. Messages are field names and codes only:
never prompt text. Importing a checked file into a workspace is `POST /api/judge-import` (Judges > Import in the dashboard).
"""
from __future__ import annotations

import argparse
import json
import sys

EXIT_OK, EXIT_REFUSED = 0, 2


def register(sub) -> argparse.ArgumentParser:
    jd = sub.add_parser("judge", help="judge definitions as files: check an exported judge, list the fixed sets (offline)")
    jsub = jd.add_subparsers(dest="judge_command", required=True)
    ck = jsub.add_parser("check", help="validate an exported judge file with the dashboard's Rust rules (exit 0 ok, 2 refused)")
    ck.add_argument("file", help="the exported judge (JSON, format cc.judge/1)")
    jsub.add_parser("fields", help="print the fixed sets a judge definition may use, as JSON")
    return jd


def run_cli(args: argparse.Namespace) -> int:
    from context_compiler import judge_store as js
    if args.judge_command == "fields":
        print(json.dumps(js.op("schema", {})["config"], indent=2))
        return EXIT_OK
    try:
        with open(args.file, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError) as e:
        print(f"error: cannot read {args.file}: {type(e).__name__}", file=sys.stderr)
        return EXIT_REFUSED
    try:
        imp = js.op("import", {"document": doc})
    except ValueError as e:
        print(f"error: {str(e)[:200]}", file=sys.stderr)
        return EXIT_REFUSED
    r = js.op("validate_version", {"body": imp["body"]})
    if r["valid"]:
        print(f"ok: {imp['slug'] or imp['name'] or 'judge'} is valid (hash {r['hash'][:12]})")
        return EXIT_OK
    for e in r["errors"]:
        print(f"refused: {e['field']}: {e['code']}", file=sys.stderr)
    return EXIT_REFUSED
