"""`context-compiler identity sync --dry-run|--apply` and `identity test`: automatic identity from the command line.

Talks to the metrics database directly (`--dsn` or CC_METRICS_DSN, like `reconcile`) and reads the same configuration the
Admin page saves; the secret is read from its reference (never printed). `--dry-run` reads the directory and prints the
plan without writing; `--apply` writes it (a plan over the safety cap needs `--confirm`). Dashboard accounts of people
who were deactivated end their sessions only when the dashboard itself runs the sync (it holds the user store); from
here the principal is disabled and its workspace tokens are revoked, and a disabled principal cannot sign in."""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Optional


def register(sub: Any) -> None:
    p = sub.add_parser("identity", help="automatic identity: sync users, groups and service principals from your directory")
    isub = p.add_subparsers(dest="identity_command", required=True)
    s = isub.add_parser("sync", help="read the directory and show (--dry-run) or write (--apply) what changes")
    mode = s.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="print the plan; write nothing")
    mode.add_argument("--apply", action="store_true", help="write the plan")
    s.add_argument("--confirm", action="store_true", help="apply a plan that is over the safety cap")
    s.add_argument("--dsn", default=None, help="the metrics database (default CC_METRICS_DSN)")
    s.add_argument("--json", action="store_true", help="print JSON")
    t = isub.add_parser("test", help="check the connection to the directory step by step (reads one row each)")
    t.add_argument("--dsn", default=None, help="the metrics database (default CC_METRICS_DSN)")
    t.add_argument("--json", action="store_true", help="print JSON")


def _dsn(dsn: Optional[str]) -> Optional[str]:
    d = dsn or os.environ.get("CC_METRICS_DSN", "")
    if not d:
        print("a database DSN is needed: --dsn or CC_METRICS_DSN", file=sys.stderr)
        return None
    return d


def render(out: dict) -> str:
    if not out.get("plan"):
        return f"not run: {out.get('error')}"
    p = out["plan"]
    s = p["summary"]
    lines = [("applied" if out.get("applied") else "dry run (nothing written)") + ":",
             f"  identities: create {s['create']}, update {s['update']}, reactivate {s['reactivate']}, adopt {s['adopt']}, deactivate {s['deactivate']}",
             f"  groups:     create {s['group_create']}, rename {s['group_update']}, remove {s['group_remove']}, members +{s['members_add']} -{s['members_remove']}",
             f"  grants:     add {s['grant_add']}, change {s['grant_change']}, remove {s['grant_remove']}",
             f"  skipped:    {s['skipped']}"]
    cap = p["cap"]
    lines.append(f"  safety cap: {cap['removed_users']} of {cap['managed_users']} managed users would be removed "
                 f"(limit {cap['limit_pct']}% or {cap['limit_count']}): " + ("OVER, needs --confirm" if cap["exceeded"] else "ok"))
    if cap.get("blocked"):
        lines.append(f"  blocked: {cap['blocked']}")
    for n in p["notes"][:20]:
        lines.append(f"  note: {n['id']} {n['reason']}")
    if out.get("error"):
        lines.append(f"  result: {out['error']}")
    return "\n".join(lines)


def run(args: Any) -> int:
    from context_compiler import identity_sync as sync
    from context_compiler import identity_sync_store as st
    dsn = _dsn(args.dsn)
    if dsn is None:
        return 2
    if args.identity_command == "test":
        import psycopg
        with psycopg.connect(dsn) as conn:
            cfg = st.get_config(conn)
            conn.rollback()
        out = sync.test_connection(cfg)
        if args.json:
            print(json.dumps(out))
        else:
            for s in out["steps"]:
                print(f"{'ok  ' if s['ok'] else 'FAIL'} {s['step']}" + (f"  ({s['error']})" if s.get("error") else ""))
        return 0 if out["ok"] else 1
    out = sync.run(dsn, apply=bool(args.apply), confirm=bool(args.confirm), trigger="cli", actor="cli")
    print(json.dumps(out) if args.json else render(out))
    return 0 if out.get("ok") else 1
