"""Adopt a LOCAL-mode install's runs into SHARED mode: attach every root run that has no cc_run_workspaces row to the
default workspace (ws_default, department General) and to its runs schema (ns_default), as shared mode reads them.

    CC_ADOPT_DSN=postgresql://... python scripts/adopt_local_data.py            # dry run (default): counts only
    CC_ADOPT_DSN=postgresql://... python scripts/adopt_local_data.py --apply    # write, in batches

What it writes, and why (see docs/deployment/migrate-local-to-shared.md):

* one cc_run_workspaces row per ROOT run (parent_run_id IS NULL, or a parent that no longer exists) with no row yet:
  workspace ws_default, principal_id NULL, credential_id NULL, chain '[]', unattributed TRUE, principal_sealed NULL.
  These runs predate attribution: no token proved who made them, so nobody is invented. `unattributed = TRUE` is the
  product's own flag for "recorded without a workspace token" (workspace_store.attribute_run). Subagent runs get no
  row of their own: shared mode resolves them through their nearest attributed ancestor (catalog_store
  RUN_WORKSPACE_SQL / RUN_NAMESPACE_SQL), exactly like live shared-mode traffic.
* in the SAME statement, a cc_run_namespaces row for each newly attributed run: the workspace's runs_schema_id
  (ns_default), assigned_by 'migration:adopt_local_data'. An existing namespace assignment (an admin's) wins
  (ON CONFLICT DO NOTHING), as in attribute_run.

It never changes an existing id, grant, membership, workspace, department or token. Each batch is one transaction
(atomic) and the selection is "root runs without a row", so an interrupted run resumes where it stopped and a second
run writes nothing. A session advisory lock stops two copies running at once.

Refuses a database that looks live (port 5432 or database `ccdb`) unless `--i-have-a-backup <dump>` names an
existing dump file modified in the last 24 hours.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

WORKSPACE = "ws_default"
ASSIGNED_BY = "migration:adopt_local_data"
LOCK_KEY = 0x6363_6164_6f70  # "ccadop": pg_advisory_lock key
LIVE_PORT, LIVE_DB = "5432", "ccdb"
MAX_BACKUP_AGE_S = 24 * 3600

#: Root runs (no parent, or a parent that is gone) with no cc_run_workspaces row.
PENDING_SQL = """SELECT r.run_id FROM cc_runs r
WHERE (r.parent_run_id IS NULL OR NOT EXISTS (SELECT 1 FROM cc_runs p WHERE p.run_id = r.parent_run_id))
  AND NOT EXISTS (SELECT 1 FROM cc_run_workspaces rw WHERE rw.run_id = r.run_id)"""

#: One batch: the workspace rows and, for exactly those, the runs-schema rows (one statement, one transaction).
BATCH_SQL = """WITH pick AS (""" + PENDING_SQL + """ ORDER BY r.run_id LIMIT %(n)s FOR UPDATE OF r SKIP LOCKED),
ins AS (
  INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id, credential_id, chain, unattributed,
                                 principal_sealed)
  SELECT run_id, %(ws)s, NULL, NULL, '[]'::jsonb, TRUE, NULL FROM pick
  ON CONFLICT (run_id) DO NOTHING RETURNING run_id, workspace_id),
ns AS (
  INSERT INTO cc_run_namespaces (run_id, namespace_id, assigned_by)
  SELECT ins.run_id, w.runs_schema_id, %(by)s FROM ins JOIN cc_workspaces w ON w.workspace_id = ins.workspace_id
  WHERE w.runs_schema_id IS NOT NULL
  ON CONFLICT (run_id) DO NOTHING RETURNING run_id)
SELECT (SELECT COUNT(*) FROM ins), (SELECT COUNT(*) FROM ns)"""

#: Counts shown before and after (and the verification set). Names are stable: tests read them.
COUNTS = {
    "runs_total": "SELECT COUNT(*) FROM cc_runs",
    "root_runs": "SELECT COUNT(*) FROM cc_runs r WHERE r.parent_run_id IS NULL OR NOT EXISTS "
                 "(SELECT 1 FROM cc_runs p WHERE p.run_id = r.parent_run_id)",
    "pending_root_runs": "SELECT COUNT(*) FROM (" + PENDING_SQL + ") q",
    "run_workspaces": "SELECT COUNT(*) FROM cc_run_workspaces",
    "run_workspaces_adopted": "SELECT COUNT(*) FROM cc_run_workspaces rw JOIN cc_run_namespaces rn USING (run_id) "
                              "WHERE rn.assigned_by = '" + ASSIGNED_BY + "'",
    "run_namespaces": "SELECT COUNT(*) FROM cc_run_namespaces",
    "root_runs_without_namespace": "SELECT COUNT(*) FROM cc_runs r WHERE r.parent_run_id IS NULL AND NOT EXISTS "
                                   "(SELECT 1 FROM cc_run_namespaces rn WHERE rn.run_id = r.run_id)",
    "run_workspaces_with_principal_from_adoption":
        "SELECT COUNT(*) FROM cc_run_workspaces rw JOIN cc_run_namespaces rn USING (run_id) "
        "WHERE rn.assigned_by = '" + ASSIGNED_BY + "' AND (rw.principal_id IS NOT NULL OR rw.credential_id IS NOT "
        "NULL OR rw.chain <> '[]'::jsonb OR NOT rw.unattributed)",
    "runs_in_unknown_workspace": "SELECT COUNT(*) FROM cc_run_workspaces rw WHERE NOT EXISTS "
                                 "(SELECT 1 FROM cc_workspaces w WHERE w.workspace_id = rw.workspace_id)",
}
#: Tables whose content must not change: a fingerprint each (count + md5 of the ordered rows).
UNCHANGED = ("cc_organizations", "cc_departments", "cc_workspace_departments", "cc_workspaces",
             "cc_workspace_members", "cc_workspace_bindings", "cc_workspace_tokens", "cc_catalog_grants",
             "cc_principals", "cc_group_members", "cc_catalogs", "cc_namespaces")


def _conninfo(dsn: str) -> dict:
    import psycopg
    return psycopg.conninfo.conninfo_to_dict(dsn)


def guard(dsn: str, backup: str | None, now: float | None = None) -> None:
    """Raise SystemExit when the DSN looks live (port 5432 or db ccdb) without a fresh existing dump file."""
    info = _conninfo(dsn)
    port, db = str(info.get("port") or "5432"), str(info.get("dbname") or info.get("user") or "")
    if port != LIVE_PORT and db != LIVE_DB:
        return
    if not backup:
        raise SystemExit(f"refused: {info.get('host')}:{port}/{db} looks like the live database; "
                         "pass --i-have-a-backup <path-to-dump> (an existing dump newer than 24 h)")
    if not os.path.isfile(backup) or os.path.getsize(backup) == 0:
        raise SystemExit(f"refused: backup {backup!r} does not exist or is empty")
    age = (now or time.time()) - os.path.getmtime(backup)
    if age > MAX_BACKUP_AGE_S:
        raise SystemExit(f"refused: backup {backup!r} is {age / 3600:.1f} h old (limit 24 h)")


def counts(conn) -> dict:
    return {k: int(conn.execute(q).fetchone()[0]) for k, q in COUNTS.items()}


def fingerprints(conn) -> dict:
    out = {}
    for t in UNCHANGED:
        if conn.execute("SELECT to_regclass(%s)", (t,)).fetchone()[0] is None:
            out[t] = None
            continue
        n, h = conn.execute(f"SELECT COUNT(*), md5(COALESCE(string_agg(x::text, '|' ORDER BY x::text), '')) "
                            f"FROM {t} x").fetchone()
        out[t] = [int(n), h]
    return out


def preflight(conn) -> list:
    """Problems that stop the adoption (empty list: fine)."""
    bad = []
    row = conn.execute("SELECT runs_schema_id, status FROM cc_workspaces WHERE workspace_id = %s",
                       (WORKSPACE,)).fetchone()
    if row is None:
        return [f"{WORKSPACE} does not exist (start the dashboard once so its schema migrations run)"]
    if row[0] is None:
        bad.append(f"{WORKSPACE} has no runs schema (runs_schema_id)")
    if row[1] != "active":
        bad.append(f"{WORKSPACE} is {row[1]}")
    if conn.execute("SELECT to_regclass('cc_workspace_departments')").fetchone()[0] is None:
        bad.append("cc_workspace_departments missing (dashboard schema migrations not run)")
    elif conn.execute("""SELECT 1 FROM cc_workspace_departments m JOIN cc_departments d USING (department_id)
                         WHERE m.workspace_id = %s AND d.is_default""", (WORKSPACE,)).fetchone() is None:
        bad.append(f"{WORKSPACE} is not in its organization's default department (General)")
    return bad


def run(dsn: str, apply: bool, batch: int = 500, out=print) -> dict:
    import psycopg
    t0 = time.monotonic()
    with psycopg.connect(dsn, autocommit=True) as conn:
        if not conn.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,)).fetchone()[0]:
            raise SystemExit("refused: another adopt_local_data run holds the lock")
        try:
            problems = preflight(conn)
            before, fp_before = counts(conn), fingerprints(conn)
            out(json.dumps({"before": before}, indent=1))
            if problems:
                raise SystemExit("refused: " + "; ".join(problems))
            written = [0, 0]
            batches = 0
            if apply:
                while True:
                    with conn.transaction():
                        a, b = conn.execute(BATCH_SQL, {"n": batch, "ws": WORKSPACE, "by": ASSIGNED_BY}).fetchone()
                    if not a:
                        break
                    written[0] += int(a)
                    written[1] += int(b)
                    batches += 1
                    out(f"batch {batches}: +{a} run_workspaces, +{b} run_namespaces")
            after, fp_after = counts(conn), fingerprints(conn)
            changed = [t for t in UNCHANGED if fp_before[t] != fp_after[t]]
            report = {"mode": "apply" if apply else "dry-run", "would_write" if not apply else "written":
                      before["pending_root_runs"] if not apply else written[0],
                      "namespaces_written": written[1], "batches": batches, "after": after,
                      "unchanged_tables_changed": changed, "seconds": round(time.monotonic() - t0, 2)}
            out(json.dumps(report, indent=1))
            if apply and (after["pending_root_runs"] or changed or after["runs_in_unknown_workspace"]
                          or after["run_workspaces_with_principal_from_adoption"]):
                raise SystemExit("verification FAILED: " + json.dumps(report))
            return report
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--apply", action="store_true", help="write (default: dry run, counts only)")
    p.add_argument("--batch", type=int, default=500)
    p.add_argument("--i-have-a-backup", dest="backup", metavar="DUMP", help="required for a live-looking database")
    a = p.parse_args(argv)
    dsn = os.environ.get("CC_ADOPT_DSN", "")
    if not dsn:
        raise SystemExit("set CC_ADOPT_DSN")
    guard(dsn, a.backup)
    run(dsn, a.apply, max(1, a.batch))
    return 0


if __name__ == "__main__":
    sys.exit(main())
