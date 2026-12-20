# Customer deployment guide

How to install, run, upgrade, back up and recover a shared (team) install of AgentQila with Docker Compose, and
what to watch. It extends, and links to, the existing documents instead of repeating them:
[security.md](../security.md) (threat model, settings reference, backup), [scale-out.md](../deployment/scale-out.md)
(proxy replicas), [dashboard-replicas.md](dashboard-replicas.md), [postgres-ha.md](postgres-ha.md),
[support-runbook.md](../support-runbook.md), [data-map.md](../data-map.md). For Kubernetes (Helm or kustomize) see
[kubernetes.md](kubernetes.md).

**Status of this guide.** The scripts, the compose file and the health endpoints were tested as stated in
docs/handoff/ent-deployment/decisions.md and the recorded outputs beside it. In short: the endpoints, the secrets
entrypoint, the backup and restore drill, the pool recovery and a manual Postgres failover were run for real; the
container images and the nginx layout were **not built or run** (no disk for the Rust build), so treat the compose
file as a reviewed starting point, not a certified one. Lines marked *(untested)* say so.

## 1. What you are installing

| Part | Image / file | Port | State |
|---|---|---|---|
| nginx (TLS, routing) | `nginx:1.27-alpine`, `deploy/nginx/cc.conf.template` | 80, 443 (the only published ports) | none |
| proxy (agents and Claude Code point here) | `Dockerfile.proxy` | 8760 | keys under `/var/lib/cc` (volume `proxystate`) |
| dashboard (people) | `Dockerfile.dashboard` | 8741 | users file and secret under `/var/lib/cc` (volume `dashstate`) |
| dashboard-live (one replica) | same image | 8741 | as above; see [dashboard-replicas.md](dashboard-replicas.md) |
| Postgres 16 | `postgres:16` | 5432, internal only | volume `pgdata` |

Shared mode (`CC_INSTALL_MODE=shared`) is what the compose file runs: every request needs a workspace token,
namespaces and grants scope what each person sees, and the database tenant role isolates workspaces.

## 2. Install

Needs Docker with Compose v2, a DNS name or two pointing at the host, a TLS certificate, and about 6 GB of disk for the
image build (the Rust extension is compiled in the build stage) plus the database.

```bash
git clone <your copy of the repository> && cd agentqila
sh deploy/prod/init-secrets.sh                  # writes ./secrets/*: random, mode 600; prints names, never values
cp deploy/prod/env.example .env.prod            # edit host names and allowed hosts
# put your certificate in secrets/tls/fullchain.pem and secrets/tls/privkey.pem (section 4)
# put provider keys in secrets/anthropic_api_key and/or secrets/openai_api_key (empty files are fine)
docker compose -f docker-compose.prod.yml --env-file .env.prod build
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d postgres
# the first proxy creates the base tables (a dashboard does not: on an empty database it reports not ready), so start it
# alone and wait until `docker compose ... ps` shows it healthy; `setup-roles` below needs those tables to exist
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --scale proxy=1 proxy
# once, as the database owner: create the tenant role that isolates workspaces (shared mode refuses to start without it)
docker compose -f docker-compose.prod.yml --env-file .env.prod run --rm --no-deps --entrypoint \
  /usr/local/bin/entrypoint.sh dashboard python -m context_compiler.cli db setup-roles --admin-dsn "$(cat secrets/cc_dsn)"
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --scale proxy=2 --scale dashboard=2
```

*(untested as a sequence: each piece was exercised separately. In particular `setup-roles` as the container's `cc`
user, which the Postgres image makes a superuser, was run through the test suite against a scratch database, not
through this compose file.)* If your `cc` database user is not a superuser, run `setup-roles` with a privileged DSN.

First start: start **one** proxy before scaling (`up -d` with `--scale proxy=1`, wait for healthy, then scale), because
the proxy creates its key files (`telemetry.key`, handoff key, attachment key) in `proxystate` on first use and two
replicas racing to create them is not something the code guards against. Sign in at `https://<dashboard host>` as
`admin` with the password in `secrets/cc_admin_password`, then create workspaces and tokens (README, "Workspaces and
tokens"). Point agents at `https://<proxy host>` with a workspace token (`x-api-key` or `Authorization: Bearer`).

### Health checks and probes

| Probe | Meaning | Use |
|---|---|---|
| dashboard `GET /api/live` | process is up (no sign-in, never counted by the rate limiter) | orchestrator liveness: restart on failure |
| dashboard `GET /api/ready` | 200 only when the database answers (2 s), `cc_runs`, `cc_workspaces` and `cc_schema_migrations` exist, and the native core is usable; else 503 with codes `database_unreachable`, `schema_missing`, `core_unavailable`. Body also has `schema.migrations` (count) and `core`. | balancer readiness: take out of rotation, do **not** restart |
| proxy `GET /__cc_live` | process is up | liveness |
| proxy `GET /__cc_ready` | local mode: 200 unless the core is unusable. Shared mode: 503 with `draining`, `listener_unhealthy`, `policy_not_loaded`, `first_tick_pending`, `replica_misconfigured`, `scale_unshared` or `core_unavailable` | readiness |

The dashboard checks the `Host` header, also for probes: send one listed in `CC_DASHBOARD_ALLOWED_HOSTS`
(`deploy/docker/healthcheck.py` does). The proxy's readiness does not probe the database after start: a database that
dies later shows as `scale.sync.errors` rising and `listener_unhealthy` in `/__cc_status`, and the proxy then follows its
fail-closed / fail-open rules ([scale-out.md](scale-out.md#bounds)) instead of leaving rotation. Alert on those.

## 3. Configuration: the variables that matter

Defaults are from the code; the full list is [security.md, "Settings reference"](../security.md#settings-reference).
"Secret" ones are given to the containers as `NAME_FILE` (a Docker secret), never in the compose file.

| Variable | Service | Default | If you get it wrong |
|---|---|---|---|
| `CC_INSTALL_MODE` | both | `local` on loopback, else `shared` | `local` on a team server: no workspace attribution or isolation |
| `CC_SECRET_KEY` (secret, 64 hex) | dashboard, proxy | secret file, created on loopback | Different values per service or replica: sessions fail on other replicas, the proxy cannot verify tokens, `replica_misconfigured`. Rotating it signs everyone out and invalidates workspace tokens. |
| `CC_ADMIN_PASSWORD` (secret) | dashboard | none off loopback: **the dashboard refuses to start** | 12+ characters, not a default. Applied on every start. |
| `CC_DASHBOARD_ALLOWED_HOSTS` | dashboard | loopback names only | Missing name: browsers get 400 (bad Host). Required off loopback. No wildcards. |
| `CC_DASHBOARD_PUBLIC_URL` | dashboard | request's own URL | Behind TLS termination without it: sign-in redirects use `http`, cookies are not `Secure`, SSO fails |
| `CC_DASHBOARD_USERS_PATH`, `CC_DASHBOARD_SECRET_PATH` | dashboard | `~/.context-compiler/...` | Must be on the shared volume for replicas |
| `CC_DASHBOARD_PUSH_TOKEN` (secret) | dashboard, proxy | unset | Unset: proxies cannot push live events to a remote dashboard |
| `CC_DASHBOARD_URL` | proxy | `http://127.0.0.1:8741` | Wrong: no live events (data still stored) |
| `CC_DASHBOARD_POOL` | dashboard | 10 (2 to 50) | Too low: pages wait on slow panels; counts toward Postgres connections |
| `CC_DASHBOARD_RATE_LIMIT_PER_MIN` | dashboard | 5000 per client address, per replica | Behind nginx everyone shares one address: 429 for the whole team. The compose default is 20000. |
| `CC_DASHBOARD_READ_ONLY` | dashboard | off | `1` refuses writes (a viewing replica); the tenant role must already exist |
| `CC_RLS_REQUIRED` | dashboard | required | `0` starts without the tenant role: isolation is then application-only (warned in Settings) |
| `CC_METRICS_DSN` / `CC_PROXY_DSN` (secret) | dashboard / proxy | none; shared mode **does not start without a database** | Several hosts allowed (see [postgres-ha.md](postgres-ha.md)) |
| `CC_PROXY_HOST`, `CC_PROXY_PORT` | proxy | `127.0.0.1`, 8760 | The image sets `0.0.0.0` (the proxy itself has no network authentication beyond workspace tokens: never publish 8760 directly) |
| `CC_UPSTREAM` | proxy | `https://api.anthropic.com` | Wrong host is refused unless listed as a provider |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` (secret) | proxy | none | Shared mode replaces the workspace token with this key; without it requests fail upstream |
| `CC_VAULT_KEY`, `CC_SINGLE_USE_KEY`, `CC_CHECKPOINT_KEY` (secret, 64 hex) | proxy | vault: key file; checkpoint: required in shared mode | Must be identical on every replica, else `replica_misconfigured` (not ready). **Losing the vault key makes stored PII tokens unrestorable.** |
| `CC_ENCRYPTION_KEY` (secret, 64 hex) | both | unset: no vault values at rest | Losing it makes stored vault values unreadable |
| `CC_TRUSTED_PROXIES` | proxy | unset: peer address | Behind nginx unset: 21 bad tokens from anyone lock everyone out. Set it to nginx's network. |
| `CC_REPLICA_ID` | proxy | random per start | Must be `[a-z0-9_-]{1,48}`; give stable ids if you read per-replica dashboards |
| `CC_DRAIN_S` | proxy | 10 (max 300) | Termination grace must be at least this plus 30 s (compose: 45 s) |
| `CC_PROXY_POOL_MAX` | proxy | 10 | 19 connections per replica by default; see sizing |
| `CC_PG_LINK_OPTIONS` | proxy | on | `0` removes the 5 s dead-link detection |
| `CC_PROXY_STORE_CONTENT` | proxy | **off** | `1` stores redacted prompt and response text (`cc_content`); see section 11 |
| `CC_PROXY_GUARD`, `CC_PROXY_TRACE` | proxy | on | Off: no runaway guard / no execution trace |
| `CC_ALLOW_KEY_MISMATCH` | proxy | off | Only for a key rotation; status shows it |
| `CC_INSTALL_ADMINS` | dashboard | unset: the bootstrap `admin` account | Comma-separated account names of the **install administrators**. In shared mode with more than one organization only they (local accounts with the admin role) may read or change provider keys, instance settings, upstreams and client profiles, feature and kill switches, extensions and debug mode, or administer an install administrator's account; any other org admin gets 403 `install_admin_required`. With one organization, and in local mode, every admin is an install administrator. See [install-admins.md](install-admins.md) |
| `CC_PROXY_STORED_KEYS` | proxy | `auto` | How this proxy uses a provider key pasted in the console: `auto` only when it has no key of its own, `on` prefers the pasted key, `off` never reads it. Set it in each proxy's environment (not the dashboard's); read once at start, so restart the proxy after a change. **Changed:** the first release let a pasted key beat the environment key; set `on` for that. See [proxy-troubleshooting.md](../proxy-troubleshooting.md#the-proxy-does-not-use-the-key-pasted-in-the-console) |

## 4. TLS

Terminate TLS in nginx (the template). Put `fullchain.pem` and `privkey.pem` in `secrets/tls/` (mounted as Docker
secrets; the private key is not in an image or the repository). To use Let's Encrypt, run certbot on the host (or a
sidecar of your choice), write the issued files to `secrets/tls/`, and `docker compose ... up -d --force-recreate nginx`
after each renewal; automation of renewal is not included. The template redirects port 80 to 443, sends HSTS, allows TLS
1.2 and 1.3 only, forwards `X-Forwarded-For` and `X-Forwarded-Proto`, and disables response buffering for streams. Set
`CC_DASHBOARD_PUBLIC_URL` to the `https://` address or sign-in will not complete. Corporate TLS (your own CA) needs
nothing extra on the server; clients must trust the CA. *(untested: nginx was not started.)*

## 5. Running replicas

```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --scale proxy=3 --scale dashboard=2
```

- **Proxy replicas**: stateless by design ([scale-out.md](scale-out.md)); any balancer; set `CC_TRUSTED_PROXIES`;
  roll one at a time and wait for `/__cc_ready` 200.
- **Dashboard replicas**: read [dashboard-replicas.md](dashboard-replicas.md) first. Summary: sessions and data are
  shared; the live stream, breakpoints and the SSO exchange are not, so one `dashboard-live` replica serves those.
  Run `dashboard` replicas for capacity and for surviving a restart; they are not a high-availability promise for live
  features.
- **Database connections**: proxy replicas x 19 + dashboard replicas x `CC_DASHBOARD_POOL` (+ `dashboard-live`) must stay
  under `max_connections - 20`. The proxy reports `pool_budget.state: tight` when it does not.

## 6. Sizing and scaling limits (measured numbers, and what has none)

Numbers come from the existing records; none were produced on a production-sized host.

| What | Figure | Source and caveat |
|---|---|---|
| Proxy replicas against one database | k = 3 replicas passes the scaling gates (identical bytes, counters, budgets, single-use) | [scale-out.md](scale-out.md), `docs/handoff/c3-r3-scale-out/ledger.md`; runs of 3,000 requests |
| Throughput of the test rig | k = 1 control 45.5 req/s of 100 offered, k = 3 38.6 req/s on a 2 vCPU CI runner (replicas, load generator and Postgres on the same 2 CPUs); a laptop with at least k + 2 cores recorded about 1.05x the single replica's p95 | ledger, c3-green-d. This is a **rig limit**, not a product ceiling; there is no measurement of requests per second on dedicated hardware |
| Shared-state freshness | spend and counters reach other replicas in about 2 s (1.8 s plus a tick); policy snapshots push 0.2 s, pull 1 s; gate p95 2 s | scale-out.md "Bounds" |
| Expired shared rows sweep | about 2,000 inbound gateway requests per second | scale-out.md |
| Connections | 19 per proxy replica by default | scale-out.md |
| Write-through of checkpoint rows | one writer connection saturated at about 47 writes/s, which is why there are 3 lanes per replica | ledger, scale-out Task 10 |
| Dashboard | one live replica; dashboards beyond that add capacity for reads only. No load test of the dashboard exists; its pool is 10 connections per replica and the default rate limit 5000 requests per minute per client address | code |
| Multi-org, hosted tenancy | not in this release (planned) | roadmap |

Starting point, **an estimate to be checked against your own load, not a measured figure**: 2 vCPU / 2 GB for Postgres,
1 vCPU / 1 GB per proxy replica, 1 vCPU / 1 GB per dashboard replica for a team of tens of people. These are the
resource limits in the compose file. Disk: the database grows with runs, spans and telemetry (no content unless
`CC_PROXY_STORE_CONTENT=1`); size it from a week of real traffic and set retention (section 11). The scratch drill's
database had 111 tables and 276 KB of dump for 2,000 audit rows, which says nothing about production volume.

## 7. Backup and restore

What to protect: (1) the **database**, (2) the **key files and secrets**, which read it. The logical dump is
[`scripts/backup_restore.py`](../../scripts/backup_restore.py) (`pg_dump -Fc` plus the key files; restore refuses a
non-empty database without `--force`). Details and the file list: [security.md](../security.md#backup-and-restore).

```bash
# dump to the host (pg_dump runs inside the Postgres container: the host needs no Postgres tools)
export CC_PG_DOCKER_CONTAINER=$(docker compose -f docker-compose.prod.yml ps -q postgres)
python scripts/backup_restore.py backup --dsn "$(cat secrets/cc_dsn)" --out /backups/cc-$(date +%F)
```

The DSN's host is not used in docker mode (the tools connect from inside the container); only user, password and database
name are read. The key files live in the Docker volumes, not on the host, so this command saves the database and the
manifest; copy the volumes as described next (or point `CC_STATE_DIR` at a host copy of them to have the script bundle
them). Also copy `secrets/` (with your secrets manager: it holds the keys that decrypt the data) and the
`dashstate` / `proxystate` volumes (`docker run --rm -v ...:/v alpine tar c /v`). Nothing in a backup is useful without the
keys, and a backup kept next to its keys is as sensitive as the data.

**Prove it works: the drill.** `scripts/dr_drill.py` backs up a scratch database, restores it into a second one and prints
PASS or FAIL: same tables, same columns, same row counts, canary rows, key files byte for byte, the schema applies again,
and the non-empty-target refusal.

```bash
CC_DR_ADMIN_DSN=postgresql://user:pw@host:5432/postgres [CC_PG_DOCKER_CONTAINER=name] python scripts/dr_drill.py
```

Recorded run: dr-drill-output.txt: PASS, 111 tables, 2,013 rows, backup
0.3 s, restore 1.5 s (small data: the RTO of the data step grows with the database; time it on a copy of yours). Run it
after every upgrade and on a schedule. **Restore into production** (database lost): create an empty `ccdb`, restore with
`backup_restore.py restore --in ...`, restore `secrets/` and the volumes, start the services. RPO is your backup interval.
Not tested: restore across a Postgres major version, point-in-time recovery, restore through the compose network.

## 8. Upgrading

**Schema version.** The database records the schema it has in `cc_schema_version` (version, time, app version,
checksum of the schema sources). The schema that exists today is the **baseline, version 1**, for a fresh install and for
one that predates the table. Later changes ship as numbered, idempotent migrations (version 2, 3, ...), applied in order
under a database lock, so replicas starting together do not race.

**Automatic (default).** On start the proxy and dashboard apply the schema as before, record the baseline, and apply any
pending migrations. An existing install's first start after this upgrade only adds the `cc_schema_version` table and its
version 1 row; nothing else changes. The database role needs DDL rights, as it always has.

**Never starts on a newer database.** If the database records a version higher than the code knows (you started an older
image after upgrading), start-up refuses and says so, before running any DDL. There are **no down-migrations**.

**Explicit mode, for locked-down installs.** Set `CC_SCHEMA_AUTO_MIGRATE=0` and the services run **no DDL** at start-up
(the application role then needs none). A missing or stale schema fails start-up and prints the command to run:

- `agentqila db migrate --status`: recorded and expected versions (read only; exit 0 current, 1 pending, 2 newer).
- `agentqila db migrate --plan`: what `--apply` would record (read only).
- `agentqila db migrate --apply --dsn <schema owner DSN>`: build and record the schema, idempotent. Run it as a role
  that may create and alter tables, after every upgrade, before starting the new image.
  This also adds the `stored_keys` column of `cc_dataplane_replica_state` (each proxy's pasted-key state); until it
  exists the proxies keep working and the Connect page shows only the proxy the dashboard reads directly.

Steps:

1. Take a backup and run the drill on it. Note the current version (`/api/version`, `/__cc_status` `version`).
2. Read `CHANGELOG.md` for the new version.
3. `docker compose ... build` (new tag). In explicit mode run `db migrate --status`, then `--apply`.
4. Roll: start **one** new dashboard first, check `/api/ready`, then the rest of the dashboards, then proxy replicas **one
   at a time**, waiting for `/__cc_ready` 200 each (drain: `CC_DRAIN_S`, then `stop_grace_period`).
5. During the roll old and new code share one schema; migrations are additive to keep that working. Check the version
   page for `match: false` on any replica.
6. Re-run the drill.

**Install administrators (shared mode with more than one organization).** Provider keys, instance settings, upstreams,
client profiles, feature switches, extensions and debug mode are one per installation. From this release, once a second organization exists, only an install administrator reaches
them: the bootstrap `admin` account by default, or the accounts named in `CC_INSTALL_ADMINS` (which then replaces the
default). Before upgrading a multi-organization install, set `CC_INSTALL_ADMINS` on every dashboard if the people who
manage keys and settings do not sign in as `admin`, and check `aq doctor` (`install.admins`). Single-organization and
local installs see no change. See
[install-admins.md](install-admins.md).

Upgrade tests so far: schema applies twice, R1 to R2 (see pilot-readiness.md item 4). A migration
from a **tagged old image was never tested** (no tag has been built yet, item 7): rehearse the first upgrade on a restored
copy.

## 9. Rollback

There is no automatic rollback. **Rolling back means restoring the backup taken before the upgrade** into a fresh
database (section 7) and running the previous image; everything recorded after the backup is lost, so take it immediately
before upgrading. Starting the previous image on the upgraded database is refused when the schema version rose; when it
did not, the old code normally runs (schema only grows) but this is **not tested**, and a changelog that says otherwise
wins. Never edit `cc_schema_version` or `cc_schema_migrations`, or drop columns by hand.

## 10. Monitoring and alerts

Everything below exists today; nothing needs new instrumentation.

| Alert on | Where | Meaning and first action |
|---|---|---|
| any replica `/__cc_ready` or `/api/ready` not 200 for > 1 minute | probes | the check codes say why; see the troubleshooting table |
| `/__cc_status` `scale.checks`, `scale.keys.mismatch` non-empty | proxy status (Account > Data plane lists every replica) | a replica has other keys: fix the secrets |
| `scale.sync.errors` rising, `scale.sync.last_age_s` > 5 | proxy status | the replica cannot reach the database; it is serving by its fail-open / fail-closed rules |
| `scale.pool_budget.state` = `tight` | proxy status | connection budget exceeded: raise `max_connections`, lower pool sizes or add a pooler |
| `scale.counters.mode` = `degraded`, `budgets.sync_errors` rising or `budgets.synced_age_s` > 5 | proxy status | limits and budgets are enforced from stale or local views |
| `version.match` = false, `core_build.status` = `stale` or `incompatible` | proxy status, `/api/version` | mismatched build: redeploy one image tag everywhere |
| `safe_to_restart` false before planned restarts | proxy status | unflushed sessions would be lost; wait or drain |
| 5xx rate and p95 latency at nginx | nginx logs / your tooling | general health |
| container restarts, OOM kills | Docker | raise limits |
| disk free on the Postgres volume | host | the database stops at 100% |
| `pg_stat_replication` not streaming, replay lag | Postgres | only with a replica ([postgres-ha.md](postgres-ha.md)) |
| `cc_quality_alerts` rows | database / dashboard Alerts page | model quality drift (duplicated per dashboard replica) |
| age of the newest backup and of the last PASS of `dr_drill.py` | your scheduler | a backup that was never restored is a hope |

Dashboards: `grafana/dashboards/cc-overview.json` and `cc-safety.json` (Postgres datasource, `grafana/datasources`) and the
OpenTelemetry export for Grafana / Databricks (`deploy/observability/`, field list `docs/telemetry-datasheet.md`; its
README lists what was not run live). Logs: `docker compose logs`; the proxy and dashboard log fixed codes, never driver
error text or secrets.

## 11. Retention and deletion

What is stored is in [data-map.md](../data-map.md) (every table, checked against its write site). Summary of what a
customer needs to decide:

| Data | Stored by default? | Where | Removed by |
|---|---|---|---|
| Prompt and response text | **no**; `CC_PROXY_STORE_CONTENT=1` stores them redacted (secrets and PII replaced) | `cc_content` | retention purge, workspace erase |
| Run titles and turn prompt previews (secrets and PII replaced, 200 chars) | yes | `cc_runs.title`, `cc_spans.metadata` | purge, erase |
| Counts, costs, token numbers, tool decision classes, guard events, rule firings, budgets | yes (no text) | `cc_runs`, `cc_llm_usage`, `cc_tool_decisions`, `cc_guard_events`, ... | purge (age) or erase (workspace) |
| PII vault values (encrypted) | yes while the vault is on | `cc_pii_vault` | purge, erase |
| Prompt scoring text | **no**; opt-in | `cc_prompt_versions` (shared by hash, not per workspace) | purge only; not removed by workspace erase |
| Staff names and emails from SSO / SCIM | when you connect an identity provider | `cc_idp_user_attrs`, `cc_principals` | remove the user in the dashboard or by SCIM; not touched by erase |
| Audit log | yes | `cc_audit_log` | purge only if listed; never by erase (the erase writes one row there) |
| Budget ledger (money record) | yes | `cc_budget_ledger`, `cc_budget_leases`, `cc_runtime_charges` | kept at least 400 / 62 / 62 days by the purge; erase keeps them unless `--include-ledger` |

**Age-based retention is not automatic.** Nothing in the product schedules a purge. Run one yourself:

```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod run --rm --no-deps dashboard --purge 90   # keep 90 days
```

(or `POST /api/admin/purge?retention_days=90` as an admin). Run it from cron or your scheduler, weekly. The purge deletes
rows older than N days from the tables in `metrics/postgres.py` `RETENTION_TABLES` in batches of 5,000 (no long lock), keeps
the budget ledger at least 400 days and the gateway tables exactly 90. Default recommendation (a decision, adjust to your
policy): 90 days, content storage off.

**Delete one workspace's data** (a person leaves, a team asks for deletion):

```bash
AQ="docker compose -f docker-compose.prod.yml --env-file .env.prod run --rm --no-deps --entrypoint /usr/local/bin/entrypoint.sh dashboard python -m context_compiler.cli db erase-workspace"
$CC --workspace ws_abc123                          # dry run: shows row counts, changes nothing (the DSN comes from the secret)
$CC --workspace ws_abc123 --yes                    # for real
$CC --workspace ws_abc123 --yes --include-ledger   # also the budget ledger, leases and charges (the money record)
```

It uses the database owner's DSN (`--dsn` or `CC_METRICS_DSN`; a tenant-role session cannot see other workspaces). It runs in one transaction (all or
nothing) and writes one `workspace_data_erased` audit row (workspace id and row count, no content). It removes the
workspace's runs and everything attached (spans, telemetry, stored content, PII-vault values, LLM usage, trace steps, tool
decisions, guard events, rule firings, attachment events, evaluations, annotations), tool-access decisions, budget events,
checkpoint rows, MCP sessions, auth events, A2A tasks and device codes. It **keeps** the workspace row, members, tokens,
bindings, quotas and budget limits (revoke or delete those in the dashboard) and the tables listed as kept above. Tested
against a scratch database seeded with three workspaces in every tenant table (`test_workspace_erase_pg.py`): only the
named workspace's rows go. Backups taken before the erase still contain the data: expire them on your backup schedule.
Telemetry already exported to your own OpenTelemetry backend is outside this tool.

## 12. Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| Dashboard container exits at once, exit code 2 | shared bind without `CC_SECRET_KEY` / `CC_ADMIN_PASSWORD` / allowed hosts; or tenant role missing | read `docker compose logs dashboard`: every problem is listed; run `db setup-roles` (section 2) |
| Container exits 78 `..._FILE is set but ... cannot be read` | a secret file is missing or unreadable | `sh deploy/prod/init-secrets.sh`, check `ls -l secrets/` |
| Browser: 400 bad host | name not in `CC_DASHBOARD_ALLOWED_HOSTS` | add it, recreate the dashboards |
| Sign-in loops or fails behind nginx | `CC_DASHBOARD_PUBLIC_URL` unset or `http://`; nginx not passing `Host` | set it to the https address |
| Signed out when the page reloads, randomly | replicas have different `CC_SECRET_KEY` or secret files | one secret for all replicas |
| User created, cannot sign in on another replica | replicas do not share the users file | one volume for all dashboard replicas |
| Whole team gets 429 from the dashboard | per-address rate limit shared behind nginx | raise `CC_DASHBOARD_RATE_LIMIT_PER_MIN` |
| Live page does not update | proxies' `CC_DASHBOARD_URL` wrong, push token mismatch, or `dashboard-live` down | check the proxy log for push errors and `dashboard-live` health |
| `/api/ready` 503 `database_unreachable` | Postgres down, wrong DSN, connections exhausted | `docker compose ps postgres`, `SELECT count(*) FROM pg_stat_activity`; the pool recovers by itself once the database answers |
| `/api/ready` 503 `schema_missing` | empty or wrong database, or no proxy has started yet | check the DSN; the base tables are created by the first proxy start, not by a dashboard: start one proxy, then restart the dashboard |
| `/api/ready` 503 `core_unavailable` | the native extension is missing or built for another API | rebuild the image; never mix image tags |
| Proxy 503 `replica_not_ready` for more than a few seconds | cannot reach the database or commit its first tick | database link, proxy log "First shared tick pending" |
| Proxy 503 `replica_misconfigured` | this replica's keys differ from the oldest live replica's | same secrets everywhere (`/__cc_status` `scale.keys.mismatch`) |
| Proxy 503 `token_*` / `attribution_unavailable` | token revoked or database unreachable | Account > Tokens; database health |
| Proxy 429 `too_many_auth_failures` for everyone | `CC_TRUSTED_PROXIES` unset behind nginx | set it to nginx's network |
| `pool_budget.state: tight` | replicas x connections > `max_connections - 20` | raise `max_connections` or lower pools |
| Restore refuses: "target database already has tables" | non-empty target | restore into an empty database, or `--force` knowing it drops what the dump describes |
| Backup script: `pg_dump` not found | no client tools on the host | `CC_PG_DOCKER_CONTAINER=<postgres container>` |
| Version page shows a mismatch | different image tags running | redeploy one tag |
| Disk full | database growth | run the purge (section 11), then `VACUUM`; add disk |
| Anything else | | [support-runbook.md](../support-runbook.md): read `/__cc_status` field by field |

## 13. Known limits (stated plainly)

- No automatic failover of Postgres is provided; see [postgres-ha.md](postgres-ha.md) for what was tested.
- The dashboard is not horizontally scalable for live features; replicas add read capacity only.
- The compose file, the images and the nginx template were not built or run end to end in this change.
- Retention is manual; the quality-drift alert is duplicated per dashboard replica; the proxy's readiness does not poll
  the database after start.
- No measurement of requests per second on dedicated hardware exists in this repository.
- Windows, macOS: Docker images are Linux; the host OS does not matter for the compose file.
