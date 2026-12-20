"""Repair turn numbers stored before restart-safe numbering.

Until the tracker continued a session's numbering after a proxy restart, every restart began the session's
turns again at 1, so rows of different turns shared a turn_seq and the run page merged them. This renumbers
stored rows per proxy process ("epoch") so each epoch continues after the previous one.

Proxy boots are the ``cc_spans`` rows named ``claude-code-session`` written by the proxy (``agent_id`` =
``claude-code``, proxy/cc_proxy.py's interceptor; ``start_time``); the dry run lists them. A run family (a root run
plus its subagent runs, which carry the root's turn at spawn) is split into epochs by those boots. The
arithmetic is in Rust (cc-runs, ``_core.runs_repair_plan``); this module only reads and writes SQL. Offsets
come from the family's ``cc_llm_usage`` rows (written by every request) and are applied to every table that has
both ``run_id`` and ``turn_seq`` (turn 0 of a later epoch maps to the offset itself). Only epochs that start
before ``--before`` (default: now; run it while the proxy is stopped) are shifted. Each (root, epoch) is applied
in one transaction together with its ``cc_runs.turns`` bump and its ``cc_turn_repairs`` row, so a re-run
changes nothing and a crash never leaves an epoch half shifted and unrecorded. Dry run unless ``--apply`` (a dry run
writes nothing, not even the repair tables).

Epochs written after restart-safe numbering already continue the stored maximum, so two guards keep them from
being shifted again: the first ``--apply`` stores its ``--before`` cutoff (``cc_turn_repair_meta``) and later runs
plan no epoch starting at or after it unless ``--past-cutoff``; and an epoch whose lowest turn is at or above
the maximum carried so far keeps offset 0 (cc-runs ``repair.rs``). A naive ``--before`` is local time; an
explicit offset (``2026-10-12T10:00:00+05:30``) or ``Z`` is honoured. The resolved cutoff is printed in UTC.

``--apply`` refuses to run (exit 3) while the proxy looks alive: a usage row newer than 60 s, or something
accepting connections on the proxy port (8760, ``--proxy-port``); ``--force`` skips the check. Partitions are
never shifted on their own: their partitioned parent is (a partitioned table and its partitions hold the same
rows).

Limits: a table's rows are placed in an epoch by its time column (created_at, timestamp, start_time or
last_used, in that order); a table with none is skipped with a warning. Boots with no request of a run in
between produce no epoch for that run.

Usage: python -m context_compiler.runs_turn_repair [--config cc.config.json] [--run UUID]
       [--before ISO8601] [--past-cutoff] [--apply [--force] [--proxy-port N]]
"""
from __future__ import annotations

import argparse
import json
import socket
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from psycopg import sql

from context_compiler import _core

_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
#: The proxy's port (proxy/cc_proxy.py); --apply refuses while something listens on it.
PROXY_PORT = 8760
#: --apply refuses while the newest usage row is younger than this (seconds): the proxy is still writing.
RECENT_USAGE_S = 60
#: The proxy's boot span: its name and the interceptor agent_id that writes it (proxy/cc_proxy.py).
_BOOT_SPAN = "claude-code-session"
_BOOT_AGENT = "claude-code"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_TIME_COLUMNS = ("created_at", "timestamp", "start_time", "last_used")
_MS = "floor(extract(epoch from {})*1000)::bigint"
_TS = "timestamptz 'epoch' + %s * interval '1 millisecond'"

_CREATE = """CREATE TABLE IF NOT EXISTS cc_turn_repairs (
    run_id      UUID NOT NULL,
    epoch_start TIMESTAMPTZ NOT NULL,
    turn_offset INTEGER NOT NULL,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (run_id, epoch_start))"""

_CREATE_META = """CREATE TABLE IF NOT EXISTS cc_turn_repair_meta (
    id        BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),
    before_ms BIGINT NOT NULL,
    set_at    TIMESTAMPTZ NOT NULL DEFAULT NOW())"""

_FAMILY = """WITH RECURSIVE fam(run_id, root) AS (
    SELECT run_id, run_id FROM cc_runs r WHERE parent_run_id IS NULL
        OR NOT EXISTS (SELECT 1 FROM cc_runs p WHERE p.run_id = r.parent_run_id)
    UNION ALL SELECT c.run_id, f.root FROM cc_runs c JOIN fam f ON c.parent_run_id = f.run_id)"""


def _aware(dt: datetime) -> datetime:
    """A naive time is local time (what a person typing --before means); an explicit offset is kept."""
    return dt.astimezone() if dt.tzinfo is None else dt


def _ms(dt: datetime) -> int:
    return (_aware(dt) - _EPOCH) // timedelta(milliseconds=1)


def _exists(conn: Any, table: str) -> bool:
    return conn.execute("SELECT to_regclass(%s) IS NOT NULL", (table,)).fetchone()[0]


def _stored_cutoff(conn: Any) -> Optional[int]:
    """before_ms stored by the first --apply, or None (also when the table does not exist yet)."""
    if not _exists(conn, "cc_turn_repair_meta"):
        return None
    row = conn.execute("SELECT before_ms FROM cc_turn_repair_meta").fetchone()
    return int(row[0]) if row else None


def _show(ms: Optional[int]) -> str:
    if ms is None:
        return "before the first boot"
    return (_EPOCH + timedelta(milliseconds=ms)).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + "Z"


def _time_tables(conn: Any) -> tuple:
    """([(table, time column)], [tables with run_id and turn_seq but no time column]). Partitions are left out:
    updating the partitioned parent updates them, listing both would shift their rows twice."""
    cols: dict = {}
    for table, col, typ in conn.execute(
            """SELECT c.table_name, c.column_name, c.data_type FROM information_schema.columns c
               JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
                    AND t.table_type = 'BASE TABLE'
               WHERE c.table_schema = current_schema()
                 AND NOT EXISTS (SELECT 1 FROM pg_class pc JOIN pg_namespace ns ON ns.oid = pc.relnamespace
                                 WHERE ns.nspname = c.table_schema AND pc.relname = c.table_name
                                   AND pc.relispartition)
                 AND c.table_name IN (
                   SELECT table_name FROM information_schema.columns WHERE table_schema = current_schema()
                   AND column_name = 'run_id'
                   INTERSECT SELECT table_name FROM information_schema.columns WHERE table_schema = current_schema()
                   AND column_name = 'turn_seq')
               ORDER BY c.table_name, c.ordinal_position"""):
        names = cols.setdefault(table, [])
        if typ.startswith("timestamp"):
            names.append(col)
    tables, skipped = [], []
    for table, names in sorted(cols.items()):
        pick = next((c for c in _TIME_COLUMNS if c in names), names[0] if names else None)
        if pick:
            tables.append((table, pick))
        else:
            skipped.append(table)
    return tables, skipped


def _where(shift: dict, col: str) -> tuple:
    parts, args = [sql.SQL("run_id = ANY(%s::uuid[])"), sql.SQL("turn_seq IS NOT NULL")], []
    if shift["start_ms"] is not None:
        parts.append(sql.SQL("{} >= {}").format(sql.Identifier(col), sql.SQL(_TS)))
        args.append(shift["start_ms"])
    if shift["end_ms"] is not None:
        parts.append(sql.SQL("{} < {}").format(sql.Identifier(col), sql.SQL(_TS)))
        args.append(shift["end_ms"])
    return sql.SQL(" AND ").join(parts), args


def _plan_roots(conn: Any, boots: list, before_ms: int, only: Optional[str]) -> list:
    """[(root, family ids, [shifts still to apply])] for every root run whose rows span several epochs."""
    done: dict = {}
    if _exists(conn, "cc_turn_repairs"):  # a database never repaired has nothing recorded (and no DDL in a dry run)
        for rid, start, off in conn.execute(
                f"""SELECT run_id::text, CASE WHEN epoch_start = '-infinity' THEN NULL
                        ELSE {_MS.format('epoch_start')} END, turn_offset FROM cc_turn_repairs"""):
            done.setdefault(rid, {})[None if start is None else int(start)] = int(off)
    where, args = "", []
    if only:
        where = "AND f.root IN (SELECT root FROM fam WHERE run_id = %s::uuid)"
        args = [only]
    rows: dict = {}
    for root, at, turn in conn.execute(
            f"""{_FAMILY} SELECT f.root::text, {_MS.format('u.created_at')}, u.turn_seq FROM cc_llm_usage u
                JOIN fam f ON f.run_id = u.run_id WHERE u.turn_seq IS NOT NULL {where}""", args):
        rows.setdefault(root, []).append((int(at), int(turn)))
    sorted_boots = sorted(set(boots))
    out = []
    for root, rs in sorted(rows.items()):
        recorded = done.get(root, {})
        # Rust maps the recorded epochs' rows back to the numbers as first stored and leaves those epochs out.
        shifts = _core.runs_repair_plan(sorted_boots, rs, before_ms, list(recorded.items()))
        if shifts:
            fam = [str(r[0]) for r in conn.execute(f"{_FAMILY} SELECT run_id FROM fam WHERE root = %s::uuid",
                                                   (root,))]
            out.append((root, fam or [root], shifts))
    return out


def repair(conn: Any, run: Optional[str] = None, before: Optional[datetime] = None, apply: bool = False,
           out: Any = None, past_cutoff: bool = False) -> dict:
    """Plan (and with apply=True write) the turn renumbering. Returns {"runs", "epochs", "rows": {table: n}}
    (what would change, or changed). Prints the per-run summary to `out` (default stdout).

    The first apply stores its cutoff (``before``) in cc_turn_repair_meta; later runs never plan an epoch
    starting at or after the stored cutoff (epochs written by restart-safe numbering) unless `past_cutoff`.
    A dry run writes nothing, not even the repair tables."""
    out = out or sys.stdout
    asked_ms = _ms(before or datetime.now(timezone.utc))
    stored = _stored_cutoff(conn)
    before_ms = asked_ms if (stored is None or past_cutoff) else min(asked_ms, stored)
    print(f"cutoff: {_show(before_ms)} (UTC); stored cutoff: {_show(stored) if stored is not None else 'none'}",
          file=out)
    if apply:
        conn.rollback()
        conn.execute(_CREATE)
        conn.execute(_CREATE_META)
        if stored is None or (past_cutoff and run is None and before_ms > stored):  # a --run never moves it
            conn.execute("""INSERT INTO cc_turn_repair_meta (id, before_ms) VALUES (TRUE, %s)
                            ON CONFLICT (id) DO UPDATE SET before_ms = EXCLUDED.before_ms, set_at = NOW()""",
                         (before_ms,))
        conn.commit()
    tables, skipped = _time_tables(conn)
    for t in skipped:
        print(f"warning: {t} has no time column; skipped", file=out)
    boots = [int(r[0]) for r in conn.execute(
        f"SELECT {_MS.format('start_time')} FROM cc_spans WHERE name = %s AND agent_id = %s ORDER BY start_time",
        (_BOOT_SPAN, _BOOT_AGENT))]
    if not apply:
        print(f"proxy boots (UTC): {len(boots)}", file=out)
        for b in boots:
            print(f"  boot {_show(b)}", file=out)
    plan = _plan_roots(conn, boots, before_ms, run)
    conn.rollback()
    stats: dict = {"runs": len(plan), "epochs": 0, "rows": {}}
    for root, fam, shifts in plan:
        print(f"run {root} ({len(fam)} run(s))", file=out)
        for s in shifts:
            stats["epochs"] += 1
            counts = {}
            for table, col in tables:
                w, a = _where(s, col)
                n = conn.execute(sql.SQL("SELECT COUNT(*) FROM {} WHERE {}").format(sql.Identifier(table), w),
                                 [fam] + a).fetchone()[0]
                if n:
                    counts[table] = n
            conn.rollback()
            lo, hi, off = s["min_turn"], s["max_turn"], s["offset"]
            rows = ", ".join(f"{t} {n}" for t, n in counts.items()) or "no rows"
            print(f"  epoch {_show(s['start_ms'])}: turns {lo}–{hi} → {lo + off}–{hi + off}"
                  f" (offset {off}); rows: {rows}", file=out)
            if off:
                for t, n in counts.items():
                    stats["rows"][t] = stats["rows"].get(t, 0) + n
            if not apply:
                continue
            conn.execute(_LOCK_TIMEOUT)
            if off:
                for table, col in tables:
                    w, a = _where(s, col)
                    conn.execute(sql.SQL("UPDATE {} SET turn_seq = turn_seq + %s WHERE {}").format(
                        sql.Identifier(table), w), [off, fam] + a)
                conn.execute("UPDATE cc_runs SET turns = GREATEST(turns, %s) WHERE run_id = %s::uuid",
                             (s["new_max_turn"], root))
            if s["start_ms"] is None:
                conn.execute("""INSERT INTO cc_turn_repairs (run_id, epoch_start, turn_offset)
                                VALUES (%s::uuid, '-infinity', %s) ON CONFLICT DO NOTHING""", (root, off))
            else:
                conn.execute(f"""INSERT INTO cc_turn_repairs (run_id, epoch_start, turn_offset)
                                 VALUES (%s::uuid, {_TS}, %s) ON CONFLICT DO NOTHING""",
                             (root, s["start_ms"], off))
            conn.commit()
    if not apply:
        conn.rollback()
    verb = "applied" if apply else "would change (dry run, pass --apply)"
    print(f"{verb}: {stats['epochs']} epoch(s) of {stats['runs']} run(s); rows: {stats['rows'] or 'none'}",
          file=out)
    return stats


def _listening(port: int, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    """True when a TCP connect to host:port succeeds."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def proxy_alive(conn: Any, port: int = PROXY_PORT) -> Optional[str]:
    """Why the proxy looks alive (a reason to refuse --apply), or None: something accepts connections on `port`
    on localhost, or the newest cc_llm_usage row is younger than RECENT_USAGE_S."""
    if _listening(port):
        return f"something is listening on localhost:{port} (the proxy port)"
    row = conn.execute("SELECT EXTRACT(EPOCH FROM NOW() - MAX(created_at)) FROM cc_llm_usage").fetchone()
    conn.rollback()
    if row and row[0] is not None and float(row[0]) < RECENT_USAGE_S:
        return f"the newest usage row is {max(float(row[0]), 0.0):.0f} s old (under {RECENT_USAGE_S} s)"
    return None


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m context_compiler.runs_turn_repair",
                                 description=__doc__.split("\n")[0])
    ap.add_argument("--config", default="cc.config.json", help="config file holding metrics_dsn")
    ap.add_argument("--run", help="only the family of this run id")
    ap.add_argument("--before", help="only epochs starting before this ISO 8601 time (default: now)")
    ap.add_argument("--past-cutoff", action="store_true",
                    help="plan epochs at or after the cutoff stored by the first --apply")
    ap.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    ap.add_argument("--force", action="store_true",
                    help="apply even when the proxy looks alive (recent usage rows or its port open)")
    ap.add_argument("--proxy-port", type=int, default=PROXY_PORT, help=f"the proxy's port (default {PROXY_PORT})")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):  # the arrows must not crash a legacy (cp1252) console
        sys.stdout.reconfigure(errors="replace")
    try:
        before = datetime.fromisoformat(args.before.replace("Z", "+00:00")) if args.before else None
        with open(args.config, encoding="utf-8") as f:
            dsn = json.load(f)["metrics_dsn"]
    except Exception as e:  # never echo the message: it may carry the config contents
        print(f"cannot read the DSN or arguments: {type(e).__name__}", file=sys.stderr)
        return 2
    try:
        import psycopg
        with psycopg.connect(dsn) as conn:
            if args.apply and not args.force:
                why = proxy_alive(conn, args.proxy_port)
                if why:
                    print(f"refusing to --apply: the proxy looks alive ({why}). Stop the proxy first, or pass "
                          "--force.", file=sys.stderr)
                    return 3
            repair(conn, run=args.run, before=before, apply=args.apply, past_cutoff=args.past_cutoff)
    except Exception as e:  # DB errors can echo the DSN: print the type only
        print(f"failed: {type(e).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
