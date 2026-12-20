#!/usr/bin/env python3
"""Map data recorded before runs existed onto runs (best effort, insert/update only, re-runnable).

    timeout 1800 python scripts/backfill_runs.py                            # dry run: counts only
    timeout 1800 python scripts/backfill_runs.py --apply                    # write
    timeout 1800 python scripts/backfill_runs.py --repair-orphans [--apply] # only the orphan repair pass
    timeout 1800 python scripts/backfill_runs.py --fill-compression [--apply] # only the compression fill pass
    timeout 1800 python scripts/backfill_runs.py --link-sessions [--apply] [--projects-root DIR]
    timeout 1800 python scripts/backfill_runs.py --fix-titles [--apply]
    timeout 1800 python scripts/backfill_runs.py --fill-agent-names [--apply] [--projects-root DIR]

The normal pass is followed by the orphan repair pass (cc_runs rows for run ids that have attributed rows but
no cc_runs row); --repair-orphans runs that pass alone. --fill-compression fills the compression columns of
existing cc_runs rows that still have all three at 0 and have trace rows (idempotent). --link-sessions links
runs without a session_id to Claude Code transcripts (default ~/.claude/projects) by token fingerprint, and
makes each session's other runs children of its root (only empty values are filled; idempotent).
--fix-titles re-titles idle root runs whose title is empty or a wrapper ("Continued session", "Message from
<sender>: ...", "<client> session . <date>") and fills the origin label where it is unknown (idempotent; good
titles are never touched). --fill-agent-names names subagent runs after their spawning Task call's description and subagent_type, read
from the same transcripts (only empty names are filled; idempotent).

The DSN comes from cc.config.json ("metrics_dsn") or CC_METRICS_DSN and is never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "python"))


def _dsn() -> str:
    try:
        v = json.loads((ROOT / "cc.config.json").read_text(encoding="utf-8")).get("metrics_dsn") or ""
    except Exception:
        v = ""
    return v or os.environ.get("CC_METRICS_DSN", "")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    ap.add_argument("--repair-orphans", action="store_true",
                    help="only insert cc_runs rows for attributed run ids that have none")
    ap.add_argument("--fill-compression", action="store_true",
                    help="only fill compression columns of existing runs (all three 0, trace rows exist)")
    ap.add_argument("--fix-titles", action="store_true",
                    help="only re-title runs with an empty or wrapper title and fill their origin")
    ap.add_argument("--link-sessions", action="store_true",
                    help="only link runs without a session_id to Claude Code transcripts")
    ap.add_argument("--fill-agent-names", action="store_true",
                    help="only name subagent runs after their Task call's description (from transcripts)")
    ap.add_argument("--projects-root", default=None,
                    help="transcript root for --link-sessions and --fill-agent-names")
    return run(ap.parse_args(argv))


def run(args) -> int:
    dsn = _dsn()
    if not dsn:
        print("no metrics_dsn in cc.config.json and CC_METRICS_DSN unset")
        return 2
    import psycopg
    from context_compiler.runs_backfill import (backfill, fill_agent_names, fill_compression, fix_titles,
                                                link_sessions, repair_orphans)
    try:
        with psycopg.connect(dsn) as conn:
            if getattr(args, "fix_titles", False):
                stats = fix_titles(conn, apply=args.apply)
            elif getattr(args, "fill_agent_names", False):
                stats = fill_agent_names(conn, projects_root=args.projects_root, apply=args.apply)
            elif getattr(args, "link_sessions", False):
                stats = link_sessions(conn, projects_root=args.projects_root, apply=args.apply)
            elif getattr(args, "fill_compression", False):
                stats = fill_compression(conn, apply=args.apply)
            else:
                stats = {} if args.repair_orphans else backfill(conn, apply=args.apply)
                stats.update(repair_orphans(conn, apply=args.apply))
    except Exception as e:
        print(f"backfill failed: {type(e).__name__}")
        return 1
    print(json.dumps({"applied": args.apply, **stats}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
