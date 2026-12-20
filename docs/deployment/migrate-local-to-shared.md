# Moving a local install's data to shared mode

This runbook moves an existing **local-mode** install (one admin, `org_default`, workspace `ws_default` "Default",
runs recorded with no workspace attribution) to **shared mode** (`CC_INSTALL_MODE=shared`) on the same database, and
optionally converts the stored person/session/conversation identifiers to pseudonyms for a telemetry privacy mode.

It was rehearsed end to end on a restored copy of a live database (1,440 runs, 178 root runs, 5.6 GB) on 2026-11-15;
the measured times are in [Rehearsal results](#rehearsal-results). Read [install-modes.md](install-modes.md) and
[customer-guide.md](customer-guide.md) first. Pseudonymised data is still personal data; it is never anonymous.

## What changes, and what does not

| Step | Writes | Never touches |
|---|---|---|
| `db setup-roles` | the `cc_tenant` role (NOLOGIN, cluster-wide), its policies and grants on every `cc_` table | data rows |
| `scripts/adopt_local_data.py --apply` | one `cc_run_workspaces` row per **root** run that has none (`ws_default`, `principal_id` NULL, `credential_id` NULL, `chain` `[]`, `unattributed` TRUE, `principal_sealed` NULL) and, in the same statement, its `cc_run_namespaces` row (`ns_default`, `assigned_by = migration:adopt_local_data`) | ids, grants, memberships, workspaces, departments, tokens, principals, catalogs (fingerprinted before/after; the script fails if any changed) |
| first shared-mode dashboard start | its own idempotent schema migrations (as on every start) | |
| privacy profile + `privacy_migrate --apply` | the identifier columns of the sites in `privacy_migrate.SITES`, in place | run ids, titles, audit log, identity/config tables, admin-action columns, A2A tables (raw by decision) |

Why these values for adopted runs: they predate attribution. No workspace token proved who started them, so the
principal stays NULL (nobody is invented) and `unattributed = TRUE` is the product's flag for "recorded without a
workspace token" (`workspace_store.attribute_run`). Subagent runs get no row of their own: shared mode resolves them
through their nearest attributed ancestor (`catalog_store.RUN_WORKSPACE_SQL` / `RUN_NAMESPACE_SQL`), exactly like live
shared-mode traffic. An existing namespace assignment wins (`ON CONFLICT DO NOTHING`).

Why the namespace row matters: without it a run is in `ns_unassigned` (catalog Legacy). A member who is granted `read`
on the runs schema `ns_default` sees nothing until the runs are in `ns_default`.

## Before the window

1. Free disk: the dump is about the size of the database's data (5.6 GB here as a plain/custom dump, less compressed);
   the privacy migration rewrites rows in place (dead tuples until autovacuum). Keep at least 2x the dump size free.
2. Decide the privacy profile per workspace (`standard`, `pseudonymised_controlled`, `aggregate_only`, ...). For
   `pseudonymised_controlled` the custodian creates a recipient key pair **offline** and gives you only the public
   key (`python -c "from context_compiler import _core; print(_core.telemetry_seal_keypair())"` returns
   `(private, public)`; the private half stays with the custodian, never on the server).
3. Decide who are members of `ws_default` and who gets `read` on `ns_default` (the migration grants nothing).
4. List every client of the proxy (Claude Code on each machine, Codex, SDK agents, scripts). Each needs a workspace
   token after the switch (section 7).
5. Know where these secrets live (names only; values never go in this document, a shell history or a ticket):
   `CC_METRICS_DSN`, `CC_PROXY_DSN`, `CC_SECRET_KEY`, `CC_ADMIN_PASSWORD`, `CC_CHECKPOINT_KEY`,
   `CC_SINGLE_USE_KEY` (optional; else the checkpoint key is used), `CC_RUNTIME_SIGNING_KEY`, `CC_ENCRYPTION_KEY`
   (if used), `CC_VAULT_KEY` (if used), `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `CC_DASHBOARD_PUSH_TOKEN` (if used), the
   telemetry key file (`CC_TELEMETRY_KEY_PATH`, default `~/.context-compiler/telemetry.key`).

**Keys that must be the same everywhere:** the privacy migration digests conversation ids with the single-use key
(`CC_SINGLE_USE_KEY`, else `CC_CHECKPOINT_KEY`) and pseudonymises people/sessions with the telemetry key. Run the
migration with exactly the values the proxy will run with, or migrated rows will not link to new rows. Without either
key in the migration's environment the conversation sites fail safely (rows unchanged, exit 4) — seen in the rehearsal.

## The move (ordered)

Windows PowerShell on the host, from the checkout that will run the services. `$dump` naming convention:
`D:\cc-backups\ccdb-YYYYMMDD-HHMM-pre-shared.dump` (any disk other than the one Postgres lives on, if possible).

### 1. Stop writers (downtime starts)

```powershell
Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:8760/__cc_shutdown?force=1"   # proxy, graceful
# stop the dashboard on 8741 (its console window / process); confirm nothing listens:
Get-NetTCPConnection -LocalPort 8741,8760 -State Listen -ErrorAction SilentlyContinue
```

Clients now get connection errors; Claude Code sessions pointed at the proxy stop working until step 8.

### 2. Back up

```powershell
$dump = "D:\cc-backups\ccdb-$(Get-Date -Format yyyyMMdd-HHmm)-pre-shared.dump"
docker exec qgraph-app-postgres-1 pg_dump -U <owner> -d ccdb -Fc -f /tmp/pre-shared.dump
docker cp qgraph-app-postgres-1:/tmp/pre-shared.dump $dump
docker exec qgraph-app-postgres-1 rm /tmp/pre-shared.dump
docker exec qgraph-app-postgres-1 pg_restore --list /dev/stdin < $dump | Select-Object -First 5   # readable?
```

Also copy `~/.context-compiler/` (users file, secret key, telemetry key, checkpoint key) next to the dump.

### 3. Tenant role (once, as the database owner)

```powershell
$env:CC_METRICS_DSN = "<owner DSN>"       # this shell only
python -m context_compiler.cli db setup-roles --admin-dsn $env:CC_METRICS_DSN
# expect: "Tenant role cc_tenant granted to <app user>; policies and grants on N table(s) in schema public applied."
```

### 4. Adopt the local runs

```powershell
$env:CC_ADOPT_DSN = $env:CC_METRICS_DSN
python scripts\adopt_local_data.py --i-have-a-backup $dump                 # dry run: read "would_write"
python scripts\adopt_local_data.py --apply --i-have-a-backup $dump         # writes; exits non-zero if verification fails
python scripts\adopt_local_data.py --apply --i-have-a-backup $dump         # proves idempotency: "written": 0
```

The script refuses port 5432 or database `ccdb` without `--i-have-a-backup` naming an existing dump newer than 24 h.
Expect `pending_root_runs: 0`, `unchanged_tables_changed: []`, `runs_in_unknown_workspace: 0`.

### 5. Shared-mode environment

Set for the dashboard and proxy processes (process environment or `.env.local`, never committed):

| Name | Dashboard | Proxy | Note |
|---|---|---|---|
| `CC_INSTALL_MODE=shared` | yes | yes | |
| `CC_METRICS_DSN` / `CC_PROXY_DSN` | yes | yes | same database |
| `CC_SECRET_KEY` | yes | yes | identical in both, else the proxy cannot verify tokens |
| `CC_ADMIN_PASSWORD` | yes | | 12+ characters; applied on every start |
| `CC_CHECKPOINT_KEY` | yes | yes | 64 hex, required in shared mode |
| `CC_RUNTIME_SIGNING_KEY` | yes | | `file:<path>` from `agentqila runtime-key init --name <name>` |
| `CC_TELEMETRY_KEY_PATH` | yes | yes | only if not the default file |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` | | yes | shared mode replaces the client's workspace token with this key upstream |
| `CC_DASHBOARD_ALLOWED_HOSTS`, `CC_DASHBOARD_PUBLIC_URL` | yes | | only when reached by a non-loopback name |

Loopback stays allowed in shared mode; the proxy bind address does not have to change.

### 6. Start the dashboard, check health

```powershell
.\scripts\start-dashboard.ps1          # with the shared-mode variables in the environment
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8741/api/ready      # 200, schema.migrations > 0
```

Sign in as `admin`, then check: Account > Workspaces shows Default in department General with its root runs;
Runs (workspace Default, window "all") lists the root runs; Account > Cost shows the org totals and an unattributed
row of 0.

### 7. Members, grants, privacy profile, tokens

1. Add members to `ws_default` and grant `read` (runs) on `ns_default` to each (Account > Workspaces / Catalog
   grants, or `PUT /api/w/ws_default/members/<user>` and `PUT /api/admin/catalog/grants`
   `{"principal", "scope": "ns_default", "privilege": "read"}`).
2. Privacy (only if not `standard`): save the profile in the workspace's Telemetry settings page (it goes through
   `telemetry_rules.save`, which writes the audit row the migration reads its history from). Then, with the proxy's
   keys in the environment (`CC_CHECKPOINT_KEY` or `CC_SINGLE_USE_KEY`, `CC_TELEMETRY_KEY_PATH`):

   ```powershell
   python -m context_compiler.privacy_migrate --workspace ws_default                       # plan
   python -m context_compiler.privacy_migrate --workspace ws_default --apply --include-unscoped
   ```

   `--include-unscoped` is right here because the install has one workspace (rows with no run link belong to it).
   Add `--include-ambiguous` only once and only if the plan shows `ambiguous > 0`: it is recorded as applied even
   when the conversation sites fail (seen in the rehearsal), and a repeat is refused. Exit 0 means nothing raw
   remains in the migrated columns; exit 4 lists what may remain. Re-run until exit 0 (it resumes).
3. Tokens: each user signs in and creates a token in their workspace (`POST /api/w/ws_default/tokens`
   `{"name": "laptop-claude-code"}` or the Tokens page). The secret is shown once. Hand it over through the person
   themself, never chat or email. Service clients (SDK agents) use a service principal's token (identity.md).
4. Optional safety net for the first days: Account > Settings `unattributed_requests = flag` forwards token-less
   requests recorded as unattributed in Default instead of refusing them (401 `credential_required`). Turn it back to
   `refuse` once every client has a token.

### 8. Start the proxy and switch clients

```powershell
.venv\Scripts\python.exe proxy\cc_proxy.py      # with the shared-mode variables and the upstream key
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8760/__cc_ready    # 200 (503 lists the reason codes)
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8760/__cc_status   # loader non-null, failures 0
```

Clients:

- **Claude Code**: `~/.claude/settings.json` `env`: `ANTHROPIC_BASE_URL=http://127.0.0.1:8760` and
  `ANTHROPIC_CUSTOM_HEADERS="X-CC-Token: <token>"` (README). The proxy sends the server's `ANTHROPIC_API_KEY`
  upstream: a Claude subscription (OAuth) login is **not** what pays for these requests any more unless
  `allow_client_provider_keys` is on.
- **Codex**: same proxy, token in `X-CC-Token` (or `Authorization: Bearer <token>` when the client's key slot is the
  token); upstream `OPENAI_API_KEY` on the proxy.
- **SDK agents / embedded SDK**: a service principal token or an application credential (onboarding-agents.md).

Downtime ends when the proxy answers ready and the first client request is attributed (Runs shows a new run in
Default with a principal).

## Health checks after the move

- `GET /api/ready` 200; `GET /__cc_ready` 200.
- `adopt_local_data.py` dry run: `pending_root_runs: 0`.
- Runs as a member: root runs visible; as a signed-in user who is not a member: none (404 on a run).
- Account > Cost: unattributed row 0 requests (or only the flagged requests from step 7.4).
- `privacy_migrate` plan for the workspace: `total` only counts the conversation sites (their digest cannot be told
  from a raw id, so they always count; the stored horizon stops a double digest).

## Rollback

- **Before privacy migration** (adoption only): set `CC_INSTALL_MODE=local` and restart both services. Local mode
  ignores workspace filters (`_workspace_runs_filter` is None), so every run shows as before; the extra
  `cc_run_workspaces` / `cc_run_namespaces` rows are harmless. To remove them anyway:
  `DELETE FROM cc_run_workspaces w USING cc_run_namespaces n WHERE n.run_id = w.run_id AND n.assigned_by = 'migration:adopt_local_data';`
  then `DELETE FROM cc_run_namespaces WHERE assigned_by = 'migration:adopt_local_data';`. The `cc_tenant` role can stay.
- **After privacy migration**: pseudonymisation is one-way (there is no sealed copy of migrated rows). The only way
  back is restoring the dump: stop both services, `pg_restore --clean --if-exists -d ccdb` from `$dump` (or restore into
  a new database and point `CC_METRICS_DSN` at it), restore `~/.context-compiler/` from the copy, set
  `CC_INSTALL_MODE=local`, start. Data recorded since the dump is lost.

## Expected downtime

Measured on the rehearsal copy (section below): adoption under 1 s, tenant role about 2 s, dashboard start about 9 s.
Dominant costs on the live system: `pg_dump` of the database (minutes for 5-6 GB) and the privacy migration of the
conversation sites (about 1.4 M trace-step rows here). Plan for 30-60 minutes including client switching.

## Risks

1. **A client without a token**: with `unattributed_requests = refuse` (default) every request gets 401
   `credential_required`; Claude Code shows an authentication error. With `flag` it is forwarded and recorded
   unattributed in Default (no person).
2. **Upstream key**: shared mode sends the proxy's `ANTHROPIC_API_KEY` upstream; missing it, every request fails
   upstream. Subscription (OAuth) billing no longer applies to proxied traffic.
3. **Key mismatch in the privacy migration** (single-use / checkpoint / telemetry key different from the proxy's):
   migrated rows do not link to new ones; there is no undo short of the dump.
4. **Members see nothing** until they are members of `ws_default` and hold `read` on `ns_default`.
5. **Privacy migration is irreversible**; session ids in old runs become pseudonyms in every view, local mode too.
6. **Disk**: the dump plus in-place rewrites; Postgres on C: with little free space can stop.
7. **`runs_30d`** on the workspaces page counts root runs of the last 30 days, not all runs.
8. Not rehearsed: the proxy in shared mode against the copy (no upstream calls were made), token use end to end,
   SSO, Docker/compose deployment.

## Rehearsal results

2026-11-15, copy `cc_rehearse` of the live database (1,440 runs, 178 root, 5.6 GB), lab Postgres in Docker.

| Step | Result | Time |
|---|---|---|
| adopt dry run | would_write 178 | 0.1 s |
| adopt apply (batch 50) | 178 run_workspaces + 178 run_namespaces, 4 batches, 12 fingerprinted tables unchanged | 0.7 s |
| adopt apply again | written 0 | 0.6 s |
| `db setup-roles` | policies on 189 tables | 1.8 s |
| shared dashboard start to `/healthz` 200 | including runtime-key init | 9.3 s |
| HTTP: workspaces / departments | Default in General, `runs_30d` 34 (root runs of the last 30 days) | 0.1 s |
| HTTP: runs (all time, ws_default) | admin 178; member with `read` on ns_default 178; non-member with the same grant 0 (404 on a run) | <1 s |
| HTTP: org cost / workspace cost | org totals, unattributed 0 requests | 19-21 s (uncached) |
| privacy plan ws_default | 1,471,714 rows over 5 sites | 3.5 s |
| privacy apply ws_default (`pseudonymised_controlled`) | runs_session 1,291; telemetry unscoped 9; conv_trace_steps 1,353,543; conv_spans 104,704; conv_prompt_usage 10,003; conv_ask_first 2,173; failed 0 | **50 min** (row by row, about 450 rows/s) |
| privacy apply 2nd workspace (`aggregate_only`, 5 runs) | 7 sessions + 3,521 conversation rows | 9 s |

Findings: the first apply, run without `CC_CHECKPOINT_KEY`, failed safely on the conversation sites but still recorded
`--include-ambiguous` as applied. So 6 rows with no timestamp stayed raw, and a repeat is refused (needs `--reset-state`).
No site converts conversation ids on rows that have no run (test rows). A NEW run attributed after the switch stores a
pseudonym and a sealed copy that the custodian key opens. Migrated rows have no sealed copy, so they cannot be
re-identified.
