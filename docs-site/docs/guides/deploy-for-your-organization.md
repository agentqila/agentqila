# Deploy for your organization

This page takes a platform engineer from an empty Linux host (or any host with Docker for Postgres) to a **shared-mode**
AgentQila that a company can use: one dashboard, one proxy that holds the provider key, workspaces with their own
tokens, budgets, and people who see only their own team's runs.

Everything here is marked **verified** (it was run on a scratch stack while this page was written) or **not verified**
(reviewed, but not run). Read the next section first.

## What was and was not verified

The walk-through was run on a scratch stack: Postgres 16 in Docker, the dashboard and the proxy as host processes from
this repository, the repository's scripted provider in place of a real model API (no provider key, no spend), and a
database named `cc_test_...` that was removed afterwards.

| Area | State | Evidence |
|---|---|---|
| Secrets from `deploy/prod/init-secrets.sh`, dashboard refuses a non-loopback bind without them | Verified | The dashboard exited with code 2 listing what was missing |
| Postgres 16, schema created by the first proxy start, tenant role, dashboard ready | Verified | `/api/ready` returned `ready: true`; `agentqila doctor --mode shared` 13 passed, 0 warnings, 0 failures |
| Department, two workspaces, a non-admin user, tokens, budget, embedded placement, all through the real HTTP API | Verified | Section [Create the organization](#create-the-organization) |
| A token is required (401 without), a revoked token or a removed member stops within seconds | Verified | 401 `credential_required` and `invalid_credential`; 401 two seconds after revoke and after member removal |
| A blocking budget stops one workspace and not the other | Verified | 400 `budget_exhausted` for the workspace over budget; the other workspace still 200 |
| Workspace isolation as a non-admin user | Verified | The run of workspace A answers 404 to a member of B; lists are empty across workspaces; at the database, the tenant role with no workspace set sees 0 of 8 rows |
| Role-based views | Verified | Operator and viewer get 403 on user, budget, audit and workspace-admin routes |
| Embedded placement, an autowired app reporting a run | Verified | An embedded run appeared in the allowed workspace; an embedded app in a `proxy_only` workspace reported `embedded_not_permitted` |
| Audit events | Verified | `user_create`, `ws_member_set`, `ws_token_create`, `catalog_grant_set`, `runtime.set`, `budget.set`, `department_create`, `application_create` and more in `/api/audit` |
| Backup and restore of the database | Verified | `scripts/backup_restore.py` into a second database: same row counts in the tables compared |
| TLS in front, with Caddy and its own internal CA | Verified (sign-in and proxy call only) | Sign-in and a proxy call through `https`, 401 without a token |
| `aq init` | Verified for a workspace admin | A non-admin member is refused (`ws_admin_required`) |
| `deploy/docker-compose.org.yml` | **Partly verified** | `docker compose config` passes and the `postgres` service came up healthy with its security settings. The dashboard and proxy images were **not built** (a multi-gigabyte Rust build); the same settings were run as host processes |
| nginx, public certificates (ACME), a corporate CA | **Not verified** | |
| Single sign-on (OIDC), SCIM | **Not verified** | Pointers only |
| A real provider, real traffic, streaming through the reverse proxy, WebSocket and live stream through it | **Not verified** | |
| More than one proxy or dashboard replica | **Not verified** here | See [Sizing and replicas](#sizing-and-replicas) for the documents that exist |
| Upgrade and rollback | **Not verified** here | Sequence from the existing guide |

## Architecture

```text
  developers / agents                         people (browsers)
  Claude Code, Codex, SDK apps                       |
        | ccwt_ token                                | HTTPS
        v                                            v
  +-------------------------------------------------------------+
  |  reverse proxy on the same host (Caddy, nginx, a balancer)  |   TLS ends here
  |  cc-proxy.example.com -> 127.0.0.1:8760                     |
  |  cc.example.com       -> 127.0.0.1:8741                     |
  +-------------------------------------------------------------+
        |                                            |
        v                                            v
  +--------------+  live events (push token)  +--------------+
  | proxy        | -------------------------> | dashboard    |
  | holds the    |                            | sign-in,     |
  | provider key |                            | workspaces,  |
  | checks token |                            | tokens,      |
  +--------------+                            | budgets      |
        |       \                             +--------------+
        |        \___________  Postgres 16  ___________|
        v                     (runs, tokens, budgets, audit, vault)
  provider API (api.anthropic.com, api.openai.com)
```

- The **proxy** is the enforcement point: it reads the workspace token, removes it, injects the provider key, applies the
  workspace's budget, tool rules and guard, and records the run against the workspace and person. It has no network
  authentication beyond workspace tokens, so never publish it without a reverse proxy.
- The **dashboard** is where administrators create departments, workspaces, users and tokens, and where people read runs.
  Embedded SDK applications (your own Python or Node services) talk to the dashboard for their policy, not to the proxy.
- **Postgres** holds everything. Prompt and response text is **not** stored unless you turn it on.
- Provider keys exist only on the proxy host. Teams hold workspace tokens, never provider keys.

Why shared mode: every request is attributed to a workspace, a token is required, namespaces and grants scope what each
person sees, and a database role isolates workspaces below the application ([Choose a mode](../getting-started/modes.md)).

## Prerequisites

| Need | Why |
|---|---|
| A Linux host, 2 vCPU and 4 GB or more for a team of tens (an estimate, see [Sizing](#sizing-and-replicas)) | Postgres, proxy, dashboard |
| Docker with Compose v2 (Postgres at least) | the database; optionally everything |
| Postgres 16 | the only database; the schema is created by the product |
| A DNS name for the dashboard and one for the proxy, and a TLS certificate for each (or one covering both) | people and agents connect over HTTPS |
| One provider API key per provider you use | held by the proxy only |
| The `context-compiler` package or the two images | [Install](../getting-started/install.md) lists the build; the package is not on PyPI yet |

## Step 1: secrets

Every secret is a random value in a file, never in a compose file or a shell history.

```bash
sh deploy/prod/init-secrets.sh secrets
```

It writes `secrets/pg_password`, `cc_dsn`, `cc_secret_key`, `cc_admin_password`, `cc_push_token`, `cc_encryption_key`,
`cc_vault_key`, `cc_single_use_key` and `cc_checkpoint_key` with mode 600, prints file names only, and never overwrites a
file that exists. It does not create the provider key files or the embedded signing key: put the provider key in
`secrets/anthropic_api_key` (and `secrets/openai_api_key` if you use it; an empty file is fine for a provider you do not
use).

Create the embedded SDK signing key once. `openssl rand -base64 32` produces the same format as
`agentqila runtime-key init` (the base64 of 32 random bytes):

```text
openssl rand -base64 32 > secrets/runtime-org.key
```

Back up `secrets/` with your secrets manager, not with the database backup: it holds the keys that read the database.
Losing `cc_vault_key` or `cc_encryption_key` makes stored vault values unreadable; rotating `cc_secret_key` signs
everyone out and invalidates workspace tokens.

## Step 2: Postgres

With the repository's hardened file (Postgres, proxy and dashboard, all published on loopback only):

```bash
cp deploy/org.env.example .env.org
docker compose -p cc-org -f deploy/docker-compose.org.yml --env-file .env.org up -d postgres
```

Edit `.env.org` first: the names people type, the dashboard's public `https://` address and the provider's base URL. The
**verified** part of this file is the `postgres` service (healthy with the dropped capabilities, password from a secret
file, no published port). To run the other two as processes, as the scratch stack did, publish the port to loopback in
an override or use your own Postgres: the DSN is `postgresql://cc:<password>@127.0.0.1:<port>/<database>`.

Your own Postgres works the same way. Give the product a database and a user that owns it. If that user is a superuser
(the `postgres:16` image's `cc` user is), the dashboard creates the tenant role itself. If it is not, run `setup-roles`
once with a privileged DSN, after the base tables exist (Step 3).

## Step 3: start the proxy first

!!! warning "The first proxy start creates the base tables"
    A dashboard started on an empty database logs `could not ensure run schema` and a traceback about `cc_spans`, and
    `/api/ready` answers 503 `schema_missing`. The base tables are created by the **proxy's** first start. Start the
    proxy, wait for `/__cc_ready`, then start the dashboard. This was found while writing this page; the existing
    customer guide said the opposite and was corrected.

The proxy's environment (values come from the secret files; shown with the installed command `aq proxy`):

```bash
export CC_INSTALL_MODE=shared
export CC_PROXY_DSN="$(cat secrets/cc_dsn)"
export CC_SECRET_KEY="$(cat secrets/cc_secret_key)"
export CC_VAULT_KEY="$(cat secrets/cc_vault_key)"
export CC_SINGLE_USE_KEY="$(cat secrets/cc_single_use_key)"
export CC_CHECKPOINT_KEY="$(cat secrets/cc_checkpoint_key)"
export CC_ENCRYPTION_KEY="$(cat secrets/cc_encryption_key)"
export CC_DASHBOARD_PUSH_TOKEN="$(cat secrets/cc_push_token)"
export ANTHROPIC_API_KEY="$(cat secrets/anthropic_api_key)"
export CC_UPSTREAM=https://api.anthropic.com
export CC_DASHBOARD_URL=http://127.0.0.1:8741
aq proxy
```

(The scratch stack ran `python -m context_compiler.cli proxy`, which is the same entry point, with `CC_UPSTREAM` pointing at
the scripted provider and a throwaway value as the key. The DSN above names `cc_dsn`, whose host is `postgres`, the
compose service name; from the host use a DSN with `127.0.0.1` and the published port.)

Shared mode needs a database, a provider key and a checkpoint key on the proxy, or it does not start. Check it:

```text
curl -s http://127.0.0.1:8760/__cc_ready
```

`{"ready": true, "checks": []}` is the answer you want. In shared mode a not-ready proxy answers 503 with one of
`draining`, `listener_unhealthy`, `policy_not_loaded`, `first_tick_pending`, `replica_misconfigured`, `scale_unshared`,
`core_unavailable`.

### The tenant role, if your database user is not a superuser

```bash
agentqila db setup-roles --admin-dsn "$(cat secrets/cc_dsn)" --app-role cc
```

`--app-role` names the dashboard's database user. Without it (or `--dsn`) the command stops with "name the dashboard's
database user". It also stops with "no single schema holds the cc_ tables" on an empty database: run it after Step 3.
With a superuser database user it is not needed; at the database, the tenant role with no workspace set saw 0 of the 8
run rows in the scratch run.

## Step 4: the dashboard

A shared dashboard that listens on anything but loopback refuses to start without `CC_SECRET_KEY` and
`CC_DASHBOARD_ALLOWED_HOSTS` (verified: exit code 2, every missing item listed). Behind a reverse proxy on the same host
it can listen on loopback and the reverse proxy forwards to it.

```bash
export CC_INSTALL_MODE=shared
export CC_METRICS_DSN="$(cat secrets/cc_dsn)"
export CC_SECRET_KEY="$(cat secrets/cc_secret_key)"
export CC_ADMIN_PASSWORD="$(cat secrets/cc_admin_password)"
export CC_DASHBOARD_PUSH_TOKEN="$(cat secrets/cc_push_token)"
export CC_ENCRYPTION_KEY="$(cat secrets/cc_encryption_key)"
export CC_DASHBOARD_ALLOWED_HOSTS=cc.example.com
export CC_DASHBOARD_PUBLIC_URL=https://cc.example.com
export CC_PROXY_URL=https://cc-proxy.example.com
export CC_RUNTIME_SECRETS_DIR="$PWD/secrets"
export CC_RUNTIME_SIGNING_KEY="file:$PWD/secrets/runtime-org.key"
export CC_AUTO_RUN_INDEXES=1
cc-dashboard --host 127.0.0.1 --port 8741
```

Why each one:

- `CC_ADMIN_PASSWORD` is the first admin's password (12 or more characters, no default). Sign in as `admin`.
- `CC_DASHBOARD_ALLOWED_HOSTS` is the DNS-rebinding defence: a request naming any other `Host` is refused (400). Add every
  name people use.
- `CC_DASHBOARD_PUBLIC_URL` is the address people type; sign-in redirects and the cookie's `Secure` flag use it.
- `CC_PROXY_URL` is the address agents use, shown in the token snippets.
- `CC_RUNTIME_SIGNING_KEY` is a **reference**, not the key: `file:<path>` must name a file **inside**
  `CC_RUNTIME_SECRETS_DIR`, or `env:CC_RUNTIME_KEY_<NAME>`. Without the folder variable the dashboard logs
  "names a key that is missing, unreadable or weak" and every `/api/runtime/*` route answers 503
  `runtime_not_configured`. `agentqila runtime-key init --dir` printed only the `file:` line; it now prints the
  folder line too. In a container, set `CC_RUNTIME_SECRETS_DIR=/run/secrets` and mount the key file as a secret; do
  **not** use `CC_RUNTIME_SIGNING_KEY_FILE`, which would put the key itself where a reference is expected.
- `CC_AUTO_RUN_INDEXES=1` builds the per-run indexes in the background. Without it the dashboard logs "17 per-run
  indexes are missing" and the run pages are slow.
- `CC_DASHBOARD_PUSH_TOKEN` must be the same on the proxy: it lets the proxy push live events.

Check it:

```text
curl -s http://127.0.0.1:8741/api/ready
curl -s http://127.0.0.1:8741/api/runtime/keys
```

The first answers `{"ready":true,"checks":[],"database":"ok",...}`; the second lists the signing key's public half.

Then run the doctor on the proxy host (read-only, exit code 0, 1 or 2):

```bash
agentqila doctor --mode shared
```

### Everything in containers

`deploy/docker-compose.org.yml` runs all three with the same settings, one replica each, published on loopback, with the
proxy started before the dashboard (`depends_on`):

```text
printf '%s' "$ANTHROPIC_API_KEY" > secrets/anthropic_api_key
```

```bash
docker compose -p cc-org -f deploy/docker-compose.org.yml --env-file .env.org build
docker compose -p cc-org -f deploy/docker-compose.org.yml --env-file .env.org up -d
```

**Not verified:** the two images were not built in this run (the Rust build is several gigabytes), so the first
`build` and `up` are the first time they run together. The multi-replica production layout with its own nginx is
`docker-compose.prod.yml`; its walk-through is the [customer deployment guide](../../../docs/deployment/customer-guide.md).
That file does not set the embedded signing key; add the two `CC_RUNTIME_*` variables and the secret as in the org file
if you use embedded applications.

### Kubernetes

A Helm chart (`deploy/helm/agentqila`) and plain kustomize manifests (`deploy/kubernetes`) run the same layout on a
cluster: proxy replicas, dashboard replicas, one live-stream dashboard, a migration Job, an external Postgres. The
operator guide, with exactly what was tested on a cluster and what was not, is
[Kubernetes deployment](../../../docs/deployment/kubernetes.md).

## Create the organization

All of this is the dashboard's own HTTP API, so you can script it; the same actions are in the Admin console. The
scratch run used the API only; the console screens for the same actions were not exercised.

Sign in once and keep the bearer token for the rest. `Host` must be one of the allowed hosts.

```text
POST /api/auth/login                  {"username": "admin", "password": "<CC_ADMIN_PASSWORD>"}   ->  {"token": "..."}
send   Authorization: Bearer <token>   on everything below
```

| Step | Request | Notes |
|---|---|---|
| A department | `POST /api/account/departments` `{"name": "Finance", "description": "..."}` | returns `id` (`dep_...`) |
| A workspace in it | `POST /api/account/onboarding/workspace` `{"name": "fin-reports", "department_id": "dep_...", "request_id": "<unique>"}` | returns `workspace_id`, `runs_namespace_id`, `catalog_id`; repeat with the same `request_id` is idempotent |
| A person | `POST /api/auth/users` `{"username": "alice", "password": "<12+ chars>", "role": "operator"}` | role is `admin`, `operator` or `viewer`, see [Roles](roles.md) |
| Put her in the workspace | `PUT /api/w/<ws>/members/alice` `{"ws_role": "operator"}` | users are in **no** workspace until added |
| Let her see the runs | `PUT /api/admin/catalog/grants` `{"principal": "alice", "scope": "<runs_namespace_id>", "privilege": "read"}` | see the warning below |
| Allow embedded apps | `PUT /api/account/workspaces/<ws>/runtime` `{"placement": "proxy_or_embedded"}` | the default is `proxy_only` |
| A budget | `PUT /api/account/budgets/<ws>` `{"limit_usd": 500, "warn_pct": 80, "enforce": "block"}` | `limit_usd` has at most 2 decimals and is above 0; `enforce` is `warn` or `block` |
| A token | `POST /api/w/<ws>/tokens` `{"name": "alice-ci", "expires_days": 7}` as a **member** | returned once: `ccwt_...` |

!!! warning "Membership alone shows no runs"
    A member who is not granted `read` on the workspace's runs namespace opens the workspace and sees **zero runs**, with
    no error. Grant `read` (or `content` for stored text) on the `runs_namespace_id` that creating the workspace
    returned. This was the least obvious step.

Things the scratch run showed that are easy to miss:

- **Tokens belong to a person.** The token of a workspace is minted by a member and works only while that person is an
  active member. An org admin who is not a member cannot hold one: add the admin to the workspace first. A viewer can
  also create a token in their own workspace.
- **Data routes read the workspace from the `X-CC-Workspace` header**, default `ws_default`. Calling `/api/runs` without
  it reads the default workspace.
- **Budgets** apply within seconds. A workspace at its limit answers 400 `budget_exhausted` (the client is told not to
  retry); other workspaces are unaffected.
- **`aq init` needs a workspace admin.** A member who is not one gets `ws_admin_required` for both `--proxy` and
  `--hybrid`. Members take a token from the dashboard (Settings > Tokens) or use `agentqila login`
  (not verified: it needs a browser approval).

## Check that it works

Send a request through the proxy. Without a token:

```text
POST https://cc-proxy.example.com/v1/messages     (no x-api-key)        ->  401 credential_required
POST https://cc-proxy.example.com/v1/messages     x-api-key: ccwt_...   ->  200
```

The token is accepted in `x-api-key`, `Authorization: Bearer` or `X-CC-Token`, and removed before the request reaches
the provider. A wrong token answers 401 `invalid_credential`; a revoked token, or a removed member, answers 401 within
about two seconds on a single proxy.

What you should then see, and did:

| Check | Expected |
|---|---|
| `GET /api/runs` with `X-CC-Workspace: <A>` as admin | the run sent with A's token |
| the same as a member of A, with the grant | that run only |
| the same as a member of B | 0 runs; the run of A by id answers 404, as if it did not exist |
| a viewer or operator on `/api/auth/users`, `/api/account/budgets`, `/api/audit`, `/api/account/workspaces` | 403 `forbidden: role '...' lacks '...'` |
| `GET /api/audit` as admin | one row per change above, with the actor |
| an embedded app (`import context_compiler.autowire` plus `CC_URL`, `CC_WORKSPACE`, `CC_CLIENT_ID`, `CC_CLIENT_SECRET`) in the allowed workspace | a run with path `embedded` |
| the same kind of app in a `proxy_only` workspace | the onboarding stage `embedded_not_permitted` |

Embedded credentials come from `POST /api/w/<ws>/applications` (`"integration_mode": "embedded"`) and then
`POST /api/w/<ws>/applications/<id>/credentials`; the secret is shown once. The [Python SDK guide](python-sdk.md) and
[Choose a mode](../getting-started/modes.md) cover the application side.

## TLS and the reverse proxy

The dashboard and the proxy speak plain HTTP and bind loopback; a reverse proxy on the same host terminates TLS. Pass the
browser's `Host` through (the dashboard checks it), set `CC_DASHBOARD_PUBLIC_URL` to the `https://` address, and turn
response buffering off for the proxy's streamed replies.

**Caddy (tested with Caddy's own internal CA, not with a public certificate):** sign-in over HTTPS and a token request
through the proxy name worked, and a request without a token answered 401.

```text
cc.example.com {
	reverse_proxy 127.0.0.1:8741
}
cc-proxy.example.com {
	reverse_proxy 127.0.0.1:8760 {
		flush_interval -1
	}
}
```

With a public DNS name Caddy obtains and renews a certificate by itself. The scratch run used `tls internal`, which is
not for production. Not tested: ACME, HTTP to HTTPS redirect, HSTS, the live event stream (`/api/events`) and the
breakpoint WebSocket through Caddy.

**nginx (not tested):** the repository's `deploy/nginx/cc.conf.template` is the reference for the multi-replica layout.
For one host:

```text
server {
    listen 443 ssl;
    http2 on;
    server_name cc.example.com;
    ssl_certificate     /etc/ssl/cc/fullchain.pem;
    ssl_certificate_key /etc/ssl/cc/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    add_header Strict-Transport-Security "max-age=31536000" always;
    location / {
        proxy_pass http://127.0.0.1:8741;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 1h;
        proxy_buffering off;
    }
}
server {
    listen 443 ssl;
    http2 on;
    server_name cc-proxy.example.com;
    ssl_certificate     /etc/ssl/cc/fullchain.pem;
    ssl_certificate_key /etc/ssl/cc/privkey.pem;
    location / {
        proxy_pass http://127.0.0.1:8760;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_read_timeout 600s;
        client_max_body_size 64m;
    }
}
```

Set `CC_TRUSTED_PROXIES` on the proxy to the reverse proxy's address, or 21 bad tokens from anyone lock everyone out
(the failure limiter then keys on the reverse proxy's address). The dashboard's own rate limit is per client address and
does not read `X-Forwarded-For`, so behind one reverse proxy the team shares it: raise
`CC_DASHBOARD_RATE_LIMIT_PER_MIN` (the compose file sets 20000).

## Single sign-on and provisioning

Not verified here. What exists in the product (shared mode only):

- **OIDC sign-in** (Microsoft Entra, Okta, Google), **SCIM 2.0** provisioning of users and groups, **group mappings** to
  workspace roles and organization roles, **service principals** for CI, **TOTP** for local accounts, and **break-glass**
  admin accounts. Setup, step by step for Entra, is `docs/identity.md` in the repository, and the security model is the
  Identity section of `docs/security.md`.
- The OIDC client secret is never entered in the dashboard: set an environment variable whose name starts with
  `CC_OIDC_` (referenced as `env:CC_OIDC_ENTRA`) or a file inside `CC_OIDC_SECRETS_DIR` (`file:<name>`). The redirect URI
  is `https://<dashboard>/auth/oidc/callback`.
- SSO cannot be turned on without a break-glass admin, and then password sign-in is refused for everyone else.
- Behind a TLS-terminating reverse proxy, the security document says the dashboard cannot see the public scheme and the
  SSO exchange's Origin check can fail unless TLS ends on the dashboard or the connection is passed through with `Host`
  preserved, while the customer guide says `CC_DASHBOARD_PUBLIC_URL` fixes it. The two disagree and neither was tested:
  test SSO behind your reverse proxy before you announce it.
- The SSO exchange code lives in one dashboard process: run one dashboard process until you have read
  [dashboard replicas](../../../docs/deployment/dashboard-replicas.md).

## Backups and restore

Back up two things: the **database** and the **secrets and key files** that read it.

```bash
export CC_PG_DOCKER_CONTAINER=cc-org-postgres-1
python scripts/backup_restore.py backup --dsn "postgresql://cc:<password>@127.0.0.1:5432/ccdb" --out /backups/cc-2026-11-22
```

`CC_PG_DOCKER_CONTAINER` runs `pg_dump` inside the Postgres container, so the host needs no Postgres tools (only the user,
password and database name of the DSN are read). The command writes `db.dump` (custom format) and a manifest, plus any
key files it finds in `CC_STATE_DIR` (`dashboard-users.json`, `dashboard-secret.key`, `vault.key`, ...). With
`CC_SECRET_KEY` set, the dashboard's session key is in your `secrets/`, not in a file in the state folder, so back up
`secrets/` and the dashboard and proxy state volumes yourself.

Restore into an **empty** database (the script refuses a non-empty one without `--force`):

```bash
python scripts/backup_restore.py restore --dsn "postgresql://cc:<password>@127.0.0.1:5432/ccdb_restored" --in /backups/cc-2026-11-22
```

Verified: a backup of the scratch database restored into a second database with the same counts of runs, usage rows,
audit rows, workspaces and tokens. Not verified: restore across Postgres major versions, point-in-time recovery, and a
restore into a running production. Prove your own restore with `scripts/dr_drill.py` and time it on a copy of your data.

## Upgrades and rollback

Not verified here; the sequence comes from the [customer guide](../../../docs/deployment/customer-guide.md), section 8:

1. Take a backup (above) and read `CHANGELOG.md`.
2. Build or install the new version. Run **one** image tag everywhere: a mismatch shows as `version.match` false and
   `core_build.status` in the proxy status.
3. Start the dashboard first: it applies schema changes (a second one starting at the same time is safe, serialised by a
   database lock). Check `/api/ready`, then restart the proxy and wait for `/__cc_ready`.
4. Rollback: stop everything, restore the pre-upgrade backup into a fresh database, start the previous version. Schema
   changes are not reversed in place.

## Sizing and replicas

These are **estimates**, not measurements. The repository has no throughput figure from dedicated hardware.

- Start with 2 vCPU and 2 GB for Postgres, 1 vCPU and 1 GB for the proxy and for the dashboard, for tens of people.
- Postgres connections: each proxy replica uses 19 by default and each dashboard replica uses `CC_DASHBOARD_POOL` (10).
  Keep the total under `max_connections` minus 20. The proxy reports `pool_budget.state: tight` when it does not.
- Proxy replicas are stateless by design and were tested at three replicas in the repository's scale-out gates
  (spend and counters reach other replicas in about two seconds): see
  [scale-out](../../../docs/deployment/scale-out.md). Every replica needs the same keys.
- Dashboard replicas add read capacity only. The live stream, breakpoints, event push and the SSO exchange live in one
  process's memory, so one replica serves those: [dashboard replicas](../../../docs/deployment/dashboard-replicas.md).
- Postgres high availability: [Postgres HA](../../../docs/deployment/postgres-ha.md).
- Disk grows with runs and telemetry. Nothing schedules a purge: run `cc-dashboard --purge 90` on a schedule if you
  want a retention window.

## Hardening checklist

| Check | How |
|---|---|
| Only the reverse proxy is reachable from the network | publish 8741 and 8760 on `127.0.0.1` only; never publish Postgres |
| Every secret is a file, none in a compose file or a shell history | Step 1; the org compose file uses `NAME_FILE` secrets |
| `CC_SECRET_KEY`, `CC_ADMIN_PASSWORD`, `CC_DASHBOARD_ALLOWED_HOSTS` set | the dashboard refuses a non-loopback bind without them |
| Change the first admin password after signing in | Admin console, or `cc-dashboard --reset-admin-password` on the host |
| Provider keys only on the proxy host | teams hold `ccwt_` tokens |
| Tenant role in place | `doctor` passes `database`; see the tenant role section |
| Prompt and response text stays off | `CC_PROXY_STORE_CONTENT` is off by default |
| Tokens expire | they always do; the default and the maximum are org settings (`CC_TOKEN_EXPIRY_HOURS` for the default) |
| Break-glass admin before SSO | required by the product |
| `CC_TRUSTED_PROXIES` set on the proxy | otherwise the failure limiter keys on the reverse proxy |
| Backups tested with a restore | `scripts/dr_drill.py` |
| Containers: `no-new-privileges`, all capabilities dropped | in the org compose file; read-only root filesystems were not tried |
| One image tag everywhere, `doctor` after every change | `agentqila doctor --mode shared` |

## Onboarding a team

1. Create the department and the team's workspace, the people, their membership and their `read` grant on the runs
   namespace (the table above).
2. Give each person a token: they open the workspace in the dashboard, then Settings > Tokens > Create token, and paste a
   snippet. Claude Code: `{"env": {"ANTHROPIC_BASE_URL": "<proxy url>", "ANTHROPIC_API_KEY": "<token>"}}`. A Python
   client: `anthropic.Anthropic(base_url="<proxy url>", api_key="<token>")`.
3. For a service, an admin of the workspace runs `aq init` in the project (it shows the diff first, `aq init --undo`
   reverses it) or creates the application and its credential in the dashboard.
   `aq init --dry-run` shows what it would write and mints nothing.
4. Set a budget for the workspace (`warn` first, `block` when you are ready).
5. Allow embedded placement only for workspaces whose applications you trust: code in the process can skip the SDK.

## Troubleshooting

Found while deploying from these documents. The general table is on [Troubleshooting](../troubleshooting.md).

| Symptom | Cause and fix |
|---|---|
| Dashboard logs `could not ensure run schema` and a traceback about `cc_spans`; `/api/ready` is 503 `schema_missing` | The database is empty and no proxy has started. Start the proxy first (Step 3), then restart the dashboard |
| `db setup-roles`: "no single schema holds the cc_ tables" | The tables do not exist yet. Run it after the proxy's first start, with `--app-role` |
| `db setup-roles`: "name the dashboard's database user" | Pass `--app-role cc` or `--dsn` |
| "CC_RUNTIME_SIGNING_KEY names a key that is missing, unreadable or weak" and `/api/runtime/*` answers 503 | `file:` must be inside `CC_RUNTIME_SECRETS_DIR`; set it. The file must hold the base64 of 32 random bytes |
| Dashboard exits with code 2 | A non-loopback bind without `CC_SECRET_KEY` or `CC_DASHBOARD_ALLOWED_HOSTS`; the message lists each |
| A member sees zero runs | Grant `read` on the workspace's runs namespace (`PUT /api/admin/catalog/grants`) |
| `/api/runs` shows the wrong workspace | Send `X-CC-Workspace: <ws>` |
| `PUT /api/account/budgets/...` answers 400 `invalid_limit` | The limit is below 0.01 or has more than 2 decimals |
| `aq init` answers `ws_admin_required` | Run it as a workspace admin, or give the person a token from the dashboard |
| An admin cannot create a token in a workspace | They are not a member; add them |
| Embedded calls fail with `embedded_not_permitted` | The workspace is `proxy_only`; set `placement` to `proxy_or_embedded` |
| 401 `credential_required` | No token; send it in `x-api-key`, `Authorization: Bearer` or `X-CC-Token` |
| 400 `budget_exhausted` | The workspace's blocking budget is spent; raise it |
| 400 "bad host" in a browser | The name is not in `CC_DASHBOARD_ALLOWED_HOSTS` |
| The dashboard logs "17 per-run indexes are missing" | Start it with `CC_AUTO_RUN_INDEXES=1` |

## What is left

Run these before you rely on the deployment: build and start the two images from `deploy/docker-compose.org.yml`, the
reverse proxy you will actually use with a real certificate (including the live event stream), SSO against your identity
provider, a request through a real provider key, an upgrade and a rollback, and any replica count above one.
