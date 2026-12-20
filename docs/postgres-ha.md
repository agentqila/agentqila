# Running the database highly available

Everything durable (runs, traces, tokens, budgets, policies, the audit log) is in one Postgres database. The proxy and the
dashboard are replaceable; the database is the part you must keep alive and recoverable. This page is the operator's
short guide. What was tested about failover, with the drill outputs, is in
[deployment/postgres-ha.md](deployment/postgres-ha.md); read its "what is and is not claimed" first.

## 1. Which Postgres

- **Use a managed, multi-zone Postgres** (RDS Multi-AZ, Cloud SQL high availability, Azure zone-redundant Flexible
  Server, or your platform team's equivalent). The provider detects a failure and moves a DNS name; you point
  `CC_PROXY_DSN` and `CC_METRICS_DSN` at that name. This is the supported production topology.
- Postgres 16 is the only version tested (`docs/compatibility.md`). Other versions are not verified.
- Needed from the server: `LISTEN/NOTIFY`, row-level security with roles, `pg_dump`/`pg_restore` access, and one
  privileged login for the one-time role setup (`aq db setup-roles`).
- **What happens during a failover.** While the database is unreachable the proxy answers 503 for token lookups after
  about 5 s (access fails closed), the dashboard's `/api/ready` answers 503, and telemetry rows queue in a bounded
  buffer and are then dropped and counted. Pools reconnect on their own within seconds once the name points at the new
  primary. Table and measurements: [deployment/postgres-ha.md](deployment/postgres-ha.md). Not tested: the proxy across a
  promotion, automatic failover under load. Plan for a short outage of the request path (seconds to a minute,
  provider-dependent), not zero.
- **Connection budget.** Each proxy replica uses about 19 connections and each dashboard replica `CC_DASHBOARD_POOL`
  (default 10). Keep proxies x 19 + dashboards x pool under `max_connections` minus 20. The proxy's status (`/__cc_status`,
  `scale.pool_budget.state` = `tight`) warns when it is exceeded.

## 2. A connection pooler (PgBouncer): read this before using one

The simplest way to stay inside the connection budget is to run fewer or smaller pools. A pooler is optional, and
**transaction pooling is not compatible with this application as it is.** What the code does that depends on a
connection being the same one from statement to statement (read from `python/context_compiler`; a grep, not a test run):

| Feature | Where | Needs one session? |
|---|---|---|
| Session-level advisory locks (`pg_try_advisory_lock`, released later with `pg_advisory_unlock` or at disconnect): connector sync, gateway reconciler, roll-up and retention jobs, privacy migration, application eval, CapMesh sync | `connector_sync.py`, `gateway_reconcile.py`, `dashboard/rollup.py`, `retention_job.py`, `privacy_migrate.py`, `application_eval.py`, `capmesh_sync.py` | **Yes.** In transaction mode the lock and its release can run on different server connections: the lock sticks or two workers both run. |
| Row-level security scope: `set_config('app.workspace_ids', ..., false)` and `SET ROLE cc_tenant` held for the life of a pooled connection, reset on checkout | `rls.py` (`set_scope`, tenant role handling) | **Yes, and it is a security matter.** On by default in shared mode (`CC_RLS_REQUIRED`). In transaction mode one request's workspace scope can be seen by another client of the same server connection. |
| Session `search_path` | `rls.py` | Yes |
| `LISTEN cc_auth` and `LISTEN cc_snapshot` (token revocation and policy snapshots reach every replica) | `identity.py` (`AuthListener`) | **Yes**: a notification only reaches the connection that issued `LISTEN`, which must stay the same one. |
| Server-side prepared statements | psycopg's default (`prepare_threshold`, 5 executions); no override was found in the code | Needs PgBouncer 1.21 or newer with `max_prepared_statements` set, in transaction mode. |

Compatible with any pooling mode (they end with the transaction): `pg_advisory_xact_lock`, `SET LOCAL ...` and
`set_config(..., true)` for `statement_timeout` and `lock_timeout`, and the audit chain's head lock.

What to do:

- Preferred: **no pooler**, a managed database with a large enough `max_connections`, and the pool-size settings
  (`CC_PROXY_POOL_MAX`, `CC_DASHBOARD_POOL`).
- If you need one, use **session mode** (`pool_mode = session`). It saves connections only for clients that connect and
  disconnect often, which these services do not; so it buys little.
- If you must use transaction mode, the listener (`LISTEN`) and the background jobs would need a direct connection to the
  database, and the tenant-role scoping would have to be switched off (`CC_RLS_REQUIRED=0`, which removes a defence
  in depth). The application has no setting that sends only some connections around the pooler, so this is not a
  configuration you can reach today. **Nothing in this repository has been run through PgBouncer.**
- Managed proxies that pool at the transaction level (RDS Proxy, for example, pins a connection to the client when the
  session state changes) are untested; assume they behave like PgBouncer.

## 3. Backup

Two things must be backed up, and **separately**: the database, and the keys that read it.

- **Database, logical.** `python scripts/backup_restore.py backup --dsn <dsn> --out <dir>` runs `pg_dump -Fc` and copies
  the local key files. Details and file list: [security.md](security.md#backup-and-restore),
  [deployment/customer-guide.md](deployment/customer-guide.md) section 7. Schedule it and keep copies off the
  host. RPO is your interval.
- **Database, physical / point-in-time.** Use the managed service's automated backups and point-in-time recovery, with a
  retention that matches your policy. The repository's scripts do not do this and point-in-time recovery was **not**
  tested here.
- **Keys and secrets**: `CC_SECRET_KEY`, `CC_ENCRYPTION_KEY`, `CC_VAULT_KEY`, `CC_SINGLE_USE_KEY`, `CC_CHECKPOINT_KEY`,
  the proxy's key files, the dashboard's signing secret and users file. Without them the restored data is unreadable
  (vault tokens, encrypted values) or every session is signed out. Back them up in your secrets manager, not with the
  database dump.
- **Prove it.** Run `scripts/dr_drill.py` against a scratch database after every upgrade and on a schedule: it backs
  up, restores into a second database and compares tables, columns, row counts and key files. A backup never restored is
  a hope.

## 4. Restore

1. Create an empty database (`backup_restore.py restore` refuses a non-empty one unless `--force`, which drops what the dump
   describes).
2. `python scripts/backup_restore.py restore --dsn <dsn> --in <dir>`; put the secrets and key files back.
3. Run `aq db setup-roles` again if your restore target is a new server (roles are server-wide, not in a database dump).
4. Start the dashboard first, then the proxies; check `/api/ready` and `/__cc_ready`.
5. Verify the audit log (next section).

Not tested: restore into a different Postgres major version, restore through the compose network, restore of a managed
snapshot into a new instance.

## 5. The audit log hash chain and a restore

`cc_audit_log` is a hash chain per organization, with a head row per chain ([audit-log-integrity.md](audit-log-integrity.md)).
How that meets a restore (reasoned from that page; **not exercised by `dr_drill.py`, which does not run `audit-verify`**):

- **A restore of one consistent dump or snapshot keeps the chain valid.** Rows, positions and the head row come back
  together, so `agentqila db audit-verify` should pass. Run it right after every restore and treat a failure as a
  stop.
- **A restore to an earlier point loses the later audit rows**, and the chain cannot tell: it is intact but shorter. If you
  anchored the head hash outside the database (the `cc-audit-head/v1 chain=... seq=... hash=...` lines `audit-verify`
  prints), compare: an anchor with a higher `seq` than the restored head proves rows were lost to the restore; an anchor
  at or below the restored head that has a different hash proves a rewrite. **Anchor the head regularly** (daily is the
  suggestion); without anchors a restore cannot be told apart from a rollback by someone with database access.
- **Mixing sources breaks it.** Restoring only some tables (the audit table from one backup, the head table from another),
  or copying rows between databases, produces `head_mismatch`, `prev_hash_mismatch` or `sequence_gap`. Restore the whole
  database from one backup.
- **Do not `--force` a restore over a live database to "repair" the log**: that rewinds it. Keep the broken copy for
  the investigation.
- Write down every restore (when, from which backup, who) outside the database, so a shorter chain has an explanation.
