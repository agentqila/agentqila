#!/usr/bin/env python3
"""Build the run indexes on the fact tables (runs.RUN_INDEX_STATEMENTS), without blocking writes.

    timeout 60 python scripts/apply_run_indexes.py            # dry run: what would run, what exists
    timeout 3600 python scripts/apply_run_indexes.py --apply  # CREATE INDEX CONCURRENTLY ..., one by one

These builds are never part of schema.sql or proxy/dashboard start (a plain CREATE INDEX would lock the
large fact tables); this script is the only caller of runs.apply_run_indexes. The DSN comes from
cc.config.json ("metrics_dsn") or CC_METRICS_DSN, as in backfill_runs.py (or from the environment
variable named by --dsn-env), and is never printed. Errors are reported by exception type only.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from backfill_runs import _dsn as _config_dsn  # noqa: E402

_EXISTING_SQL = """SELECT c.relname, i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = current_schema() AND c.relname = ANY(%s)"""


def _index_names() -> list:
    from context_compiler.runs import RUN_INDEX_STATEMENTS, _INDEX_NAME
    return [(_INDEX_NAME.search(s).group(1), s) for s in RUN_INDEX_STATEMENTS]


def dry_run(dsn: str) -> int:
    import psycopg
    pairs = _index_names()
    try:
        with psycopg.connect(dsn, options="-c default_transaction_read_only=on") as conn:
            existing = dict(conn.execute(_EXISTING_SQL, ([n for n, _ in pairs],)).fetchall())
    except Exception as e:
        print(f"could not read existing indexes: {type(e).__name__}")
        return 1
    print("dry run (nothing written); --apply would run, one at a time in autocommit:")
    for name, stmt in pairs:
        if stmt.startswith("DROP"):
            state = "exists: will be dropped" if name in existing else "absent: nothing to drop"
        elif name not in existing:
            state = "absent"
        else:
            state = "exists" if existing[name] else "exists INVALID (dropped and rebuilt on --apply)"
        print(f"  [{state}] {stmt}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true", help="build the indexes (default: dry run)")
    ap.add_argument("--dsn-env", default="", help="read the DSN from this environment variable instead")
    args = ap.parse_args()
    dsn = os.environ.get(args.dsn_env, "") if args.dsn_env else _config_dsn()
    if not dsn:
        print("no DSN: metrics_dsn in cc.config.json / CC_METRICS_DSN (or --dsn-env) unset")
        return 2
    if not args.apply:
        return dry_run(dsn)
    from context_compiler.runs import apply_run_indexes
    out = apply_run_indexes(dsn)
    for name, result in out.items():
        print(f"  {'ok   ' if result == 'ok' else 'ERROR'} {name}" + ("" if result == "ok" else f": {result}"))
    return 0 if set(out.values()) == {"ok"} else 1


if __name__ == "__main__":
    sys.exit(main())
