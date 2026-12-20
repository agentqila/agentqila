# Postgres availability and failover

AgentQila keeps all durable state in one Postgres database. This page says what the application does when that
database restarts or fails over, gives a reference layout, and states exactly what was tested.

**What is and is not claimed.** Tested: the application's connection pools recover from a database restart, and the
dashboard's pool follows a manual promotion of a streaming replica through a two-host connection string, with no data
lost for a row that had reached the replica. **Not** tested, and not provided by this project: automatic failure
detection and promotion (Patroni, repmgr, a cloud provider's managed failover), synchronous replication, a multi-node
failover under load, or the proxy (as opposed to the dashboard pool) across a promotion. Do not describe an install as
highly available on the strength of this page alone.

## What the application does when the database goes away

| Component | During the outage | After the database is back |
|---|---|---|
| Dashboard pool (`psycopg_pool`) | Requests that need the database fail (HTTP 5xx or an error body); `/api/ready` answers 503 `database_unreachable`; `/api/live` stays 200 | Replaces dead connections on checkout (`check_connection`, added in this change). Measured: 0 failed probes after the restart, first success 1.0 to 1.8 s after `docker restart` (`scripts/pg_restart_check.py`). Before the change the first requests after a restart failed on a stale connection. |
| Proxy pool and listener | Token lookups fail closed (503) once the listener has been unhealthy for 5 s; budgets follow `cost_rules_fail`; counters fall back to a local share; checkpoint and record-once run cold; telemetry queues are bounded and drop (counted). Table in [scale-out.md](scale-out.md#bounds). | Pool `reconnect_timeout` is 5 s (a failed cycle restarts at 1 s) and every connection has TCP keepalives and a 5 s user timeout (Linux), so a dead link is noticed in about 5 s and recovery follows within seconds. Both pools now also validate connections on checkout. The proxy's recovery is the documented behaviour of the scaling tests; it was not re-measured here. |
| Telemetry writer (`PostgresSink`) | Rows queue in memory (bounded), then are dropped and counted | Resumes; rows dropped during the outage are lost |

## Reference layout

```
clients -> nginx -> proxy replicas ----\
                 -> dashboard replicas --+--> primary  --streaming WAL-->  replica (hot standby)
                                         \-> (connection string lists both hosts)
```

1. **Managed Postgres (recommended).** Use your cloud's multi-AZ service (RDS Multi-AZ, Cloud SQL HA, Azure Flexible
   Server zone redundancy). The provider detects failure and moves a DNS name or endpoint; point `CC_PROXY_DSN` and
   `CC_METRICS_DSN` at that name. Applications reconnect as in the table above. Set the provider's backup retention
   and test a restore with `scripts/dr_drill.py` against a scratch instance. Requirements the application has:
   Postgres 16 (the only version tested), `LISTEN/NOTIFY` (used for policy snapshots, so a pooler such as PgBouncer must run
   in session mode for the proxy's listener connection, or be bypassed for it), row-level security and roles
   (`aq db setup-roles` needs a privileged user once).
2. **Self-managed primary and one streaming replica.** What `scripts/pg_failover_drill.py` builds and checks:

   ```
   # primary postgresql.conf            # primary pg_hba.conf
   wal_level = replica                  host replication replicator <replica-address>/32 scram-sha-256
   max_wal_senders = 5
   hot_standby = on
   ```

   Create the role (`CREATE ROLE replicator WITH REPLICATION LOGIN PASSWORD '...'`), then on the replica host
   `pg_basebackup -h <primary> -U replicator -D $PGDATA -R -X stream` (`-R` writes `standby.signal` and the connection
   settings) and start Postgres. Check `SELECT state FROM pg_stat_replication` on the primary shows `streaming`.
   Add `max_connections` for every replica of every service (see the connection budget in scale-out.md).
3. **Connection string for failover.** List both hosts and require the writable one, so a client that finds the old
   primary down or demoted moves on to the new one without a configuration change:

   ```
   postgresql://cc:<password>@db1:5432,db2:5432/ccdb?target_session_attrs=read-write&connect_timeout=3
   ```

   libpq tries the hosts in order and accepts only a server that is not in recovery. The proxy adds its keepalive
   options to such a string correctly (`scale.link_dsn`). `connect_timeout=3` keeps a dead host from stalling a connection
   attempt.
4. **Promotion** is yours: `SELECT pg_promote()` on the replica (or your tool's equivalent). After a promotion the old
   primary must be rebuilt as a replica (`pg_rewind` or a new base backup) before it rejoins; never let it accept writes
   while the new primary does.

## Measured in the failover drill (`docs/handoff/ent-deployment/pg-failover-drill-output.txt`)

Local containers, Postgres 16, asynchronous replication, idle system:

- replica streaming 1.4 s after start; a row written through the pool reached the replica 0.44 s later;
- primary stopped: a write through the pool failed (the replica is read-only, so there is no split brain);
- `pg_promote()` returned about 5 s after the stop (including the manual steps of the script, not a detection time);
- the pool wrote again 0.7 s after promotion with no restart of the application, and both the row written before the
  failure and the one written after were present on the new primary.

**What this does not show.** Asynchronous replication can lose the last committed transactions if the primary dies before
they reach the replica: the drill verified the row had arrived first. Under write load the loss window is the
replication lag (watch `pg_stat_replication.replay_lag`). If that is not acceptable use synchronous replication
(`synchronous_standby_names`) at a latency cost, or a managed service that provides it. Budget counters are additive
and flush every tick, so a failover can lose at most the unflushed tick plus the replication lag of recorded spend.

## Operating checklist

- Alert when `pg_stat_replication` shows no `streaming` replica, or replay lag exceeds your recovery point objective.
- After a promotion: check `/api/ready` on the dashboards and `/__cc_ready` on the proxies (200 everywhere), Account >
  Data plane (every replica live, `sync errors` not rising), and run `python scripts/dr_drill.py` against a fresh
  backup of the new primary.
- Take base backups and WAL archives from the primary (or use the managed service's point-in-time recovery). The logical
  dump in [security.md, "Backup and restore"](../security.md#backup-and-restore) is the portable backup; it is not a
  point-in-time one.
