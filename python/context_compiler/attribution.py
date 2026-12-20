"""Run attribution gap repair.

A root run with no `cc_run_workspaces` row is invisible to shared-mode reads (inner joins, RLS run tables). The proxy
writes the row when a request carries an identity, so runs recorded before the install attributed traffic (or while
the attribution hook failed) have none. `backfill_unattributed_roots` makes that an explicit, idempotent state: the
install's default workspace, `unattributed = TRUE`, no principal, plus the workspace's runs-schema namespace row in
the SAME statement so the two tables cannot diverge.

Semantics (cc-catalog's, mirrored here in one SQL statement; Python only executes it):
* only a ROOT run (no parent, or a parent that no longer exists) is attributed; children follow their root;
* an existing `cc_run_workspaces` row is never changed, whatever its workspace (a shared-mode explicit row stays);
* an existing `cc_run_namespaces` row (an admin's assignment) is never changed (ON CONFLICT DO NOTHING);
* a `ws_default` unattributed row that lacks its namespace row gets it (the divergence this repairs); other
  workspaces' rows are never touched.
"""
from __future__ import annotations

from typing import Any

DEFAULT_WORKSPACE = "ws_default"
#: `assigned_by` of a namespace row this repair writes, and of one the write path makes for an unattributed run.
ASSIGNED_BY = "attribution:backfill"
WRITE_ASSIGNED_BY = "attribution:default"

BACKFILL_SQL = """WITH pending AS (
  SELECT r.run_id FROM cc_runs r
  WHERE (r.parent_run_id IS NULL OR NOT EXISTS (SELECT 1 FROM cc_runs p WHERE p.run_id = r.parent_run_id))
    AND NOT EXISTS (SELECT 1 FROM cc_run_workspaces rw WHERE rw.run_id = r.run_id)
    -- nowhere to attribute to before the one-time migration made the workspace: its foreign key would refuse every row
    AND EXISTS (SELECT 1 FROM cc_workspaces w0 WHERE w0.workspace_id = %(ws)s)),
ins AS (
  INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id, credential_id, chain, unattributed, principal_sealed)
  SELECT run_id, %(ws)s, NULL, NULL, '[]'::jsonb, TRUE, NULL FROM pending
  ON CONFLICT (run_id) DO NOTHING RETURNING run_id),
ns AS (
  INSERT INTO cc_run_namespaces (run_id, namespace_id, assigned_by)
  SELECT x.run_id, w.runs_schema_id, %(by)s
  FROM (SELECT run_id FROM ins
        UNION SELECT rw.run_id FROM cc_run_workspaces rw
        WHERE rw.workspace_id = %(ws)s AND rw.unattributed
          AND NOT EXISTS (SELECT 1 FROM cc_run_namespaces n WHERE n.run_id = rw.run_id)) x
  JOIN cc_workspaces w ON w.workspace_id = %(ws)s
  WHERE w.runs_schema_id IS NOT NULL
  ON CONFLICT (run_id) DO NOTHING RETURNING run_id)
SELECT (SELECT COUNT(*) FROM ins), (SELECT COUNT(*) FROM ns)"""

COUNT_SQL = """SELECT COUNT(*) FROM cc_runs r
WHERE (r.parent_run_id IS NULL OR NOT EXISTS (SELECT 1 FROM cc_runs p WHERE p.run_id = r.parent_run_id))
  AND NOT EXISTS (SELECT 1 FROM cc_run_workspaces rw WHERE rw.run_id = r.run_id)"""


def backfill_unattributed_roots(conn: Any) -> dict:
    """Attribute every root run that has no `cc_run_workspaces` row to ws_default (unattributed) and write the missing
    namespace rows of ws_default's unattributed runs. Idempotent. Returns `{"attributed": n, "namespaced": m}`;
    the caller commits."""
    a, n = conn.execute(BACKFILL_SQL, {"ws": DEFAULT_WORKSPACE, "by": ASSIGNED_BY}).fetchone()
    return {"attributed": int(a), "namespaced": int(n)}


def main(argv: list | None = None) -> int:
    """`python -m context_compiler.attribution [--apply]`: DSN from CC_METRICS_DSN. A dry run (the default) only
    counts the root runs with no workspace row; `--apply` writes them (one transaction, idempotent)."""
    import argparse
    import os
    import psycopg
    ap = argparse.ArgumentParser(prog="context_compiler.attribution")
    ap.add_argument("--apply", action="store_true", help="write the rows (default: count only)")
    args = ap.parse_args(argv)
    dsn = os.environ.get("CC_METRICS_DSN", "")
    if not dsn:
        print("CC_METRICS_DSN is not set")
        return 2
    with psycopg.connect(dsn) as conn:
        if not args.apply:
            print({"pending_roots": pending_roots(conn)})
            return 0
        out = backfill_unattributed_roots(conn)
        conn.commit()
        print(out)
    return 0


def pending_roots(conn: Any) -> int:
    """How many root runs have no workspace row (the dry-run count)."""
    return int(conn.execute(COUNT_SQL).fetchone()[0])


if __name__ == "__main__":
    raise SystemExit(main())
