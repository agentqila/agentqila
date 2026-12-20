# Running 2 or more dashboard replicas

The proxy scales out by design ([scale-out.md](scale-out.md)). The dashboard does not: it was built as one process
(decision SO26 of the scale-out plan: "the dashboard stays one replica"; shared sessions and a shared live stream are
planned with the hosted control plane). This page says what happens if you run several anyway, read from the code,
and the arrangement `docker-compose.prod.yml` uses so that you get the capacity without the failures.

**Short version.** Everything that matters for correctness (users' data, runs, budgets, tokens, audit, policies) is in
Postgres and is the same through every replica. Sessions are signed, not stored. What each replica keeps in its own
memory is the **live event stream, the breakpoint WebSocket, the SSO sign-in exchange code, a response cache and the
per-address rate limiter**. The compose file therefore runs N ordinary `dashboard` replicas plus **exactly one**
`dashboard-live` replica, and the reverse proxy sends the in-memory features to that one. This arrangement has been
checked for validity (`docker compose config`) and every row below was read from the code; it has **not** been run
end to end with two live replicas (see "What was and was not verified").

## Stateless, and what is not

| Thing | Where it lives | With 2+ replicas | Fix or documented limit |
|---|---|---|---|
| Sessions and API tokens | signed with `CC_SECRET_KEY` (`dashboard/security.py`, `token_secret`); nothing stored server side | Valid on every replica **if all replicas have the same `CC_SECRET_KEY`** (or the same secret file) | Same key everywhere. Without it each replica creates its own secret file and every request that lands on another replica is signed out. The compose file passes one Docker secret to all of them. |
| User accounts (`UserStore`) | the file `CC_DASHBOARD_USERS_PATH` (also mirrored into Postgres as principals) | A replica reads the file again when it changes on disk (stat per call) and every change takes a file lock, so replicas **on the same host sharing one volume** agree. Replicas on different hosts with separate disks do not: a user created on one cannot sign in on another | Share one volume (compose: `dashstate` at `/var/lib/cc`). On several hosts use a shared file system that honours file locks (NFS needs care) or run all dashboards on one host. Not tested across hosts. |
| First admin password | printed once by the first replica **only on a loopback bind with no admin yet**; on any other bind `CC_ADMIN_PASSWORD` is mandatory (12+ characters, not a default) and is applied on every start | Not a problem off loopback: every replica applies the same password, under the file lock. On a loopback bind two replicas starting together would each try to create the admin: do not run replicas on loopback | Always set `CC_ADMIN_PASSWORD` (the compose file does, from a secret). After the first sign-in change it in the UI; note that on the **next start** the environment value is applied again and overwrites the UI change, so rotate the secret file instead. |
| Schema setup, the one-time R2 migration, tenant-role setup | run at start by each replica | Serialised by a Postgres advisory lock (`SCHEMA_LOCK_SQL`) and a `cc_schema_migrations` marker, so replicas starting together are safe (found in `_DashboardDB`, `rls.ensure_roles`; the scaling test starts several together) | none needed. For a schema upgrade, start one replica first anyway (see the upgrade section of the customer guide). |
| Live event stream (SSE, `SSEManager`) | the memory of the replica that received the event | The proxies push each event to one dashboard (`CC_DASHBOARD_URL`); only browsers connected to **that** replica see it. Through a round-robin balancer a user would see roughly 1 / N of the live events and the rest only after a page refresh | Compose points the proxies at `dashboard-live` and nginx sends `/api/events` there. Limit: live updates have no failover; if `dashboard-live` is down, live updates stop and pages still work on refresh. Stored data is unaffected. |
| Breakpoint manager and WebSocket (`/api/breakpoints/*`) | conditions, held events and WebSocket clients in one replica's memory | A condition configured on replica A is unknown to B; a held request resumed through B's socket does nothing | Same routing as above: `/api/breakpoints/` goes to `dashboard-live`. Limit: held breakpoints are lost if that process restarts. |
| SSO (OIDC) exchange code | memory of the replica that served `/auth/oidc/callback`, 60 s, single use ([identity.md](../identity.md)) | The browser then calls `/api/auth/oidc/exchange`; if that lands on another replica the code is unknown and the person signs in again | Both paths go to `dashboard-live` in the nginx template. The `cc_oidc` cookie (state, nonce, PKCE verifier) is signed and travels with the browser, so it works on any replica. |
| Rate limiter (`AccessControl._rate_limited`) | a dict per process, keyed by the TCP peer address, **5000 requests per minute** by default | Per replica, so the effective limit is N times higher. Worse, behind a reverse proxy the peer is the proxy: everyone shares one bucket on each replica. Public routes (`/api/live`, `/api/ready`, sign-in) are not counted | Set `CC_DASHBOARD_RATE_LIMIT_PER_MIN` (added for this; the compose file sets 20000). Set `CC_TRUSTED_PROXIES` to your proxy's addresses so each client behind it gets its own bucket (see security.md). |
| Failed sign-in aggregator, OAuth and SCIM failure limiters | per process | Failures are counted per replica (N times the allowance); audit rows still go to Postgres | Documented limit. Put a login rate limit in nginx (`limit_req`) if you need a hard bound. |
| 24 h aggregate cache (`_ttl_cache`, `_cached`) | per process, short TTL | Two replicas can show slightly different numbers for a few seconds after new data | Documented limit; no stale data beyond the TTL. |
| Catalog snapshot cache (`SnapshotCache`) | per process, keyed by the hierarchy version in Postgres | Cannot be stale: each request checks the version | none needed |
| Background loops (stale-span reaper every 15 min, quality-drift check every 15 min, connector runner, gateway reconciler) | started in every replica | The reaper is idempotent; the gateway reconciler and each connector sync hold a Postgres advisory lock, so only one runs; the **quality-drift check is not locked: every replica writes the same alert row**, so N replicas give N duplicate `cc_quality_alerts` rows per drift | Documented limit. Count `cc_quality_alerts` per (agent, minute) as one. A fix (advisory lock around the check) is small but is a product change, left for the owner. |
| Uploaded or generated files | none: the dashboard keeps no uploads on disk | none | none |
| Read-only mode (`CC_DASHBOARD_READ_ONLY=1`) | per process flag | consistent only if set on all replicas | set it in the shared environment |

## Verified in code, not by a live two-replica run

`dashboard/server.py`, `dashboard/access.py`, `dashboard/auth.py`, `oidc_api.py`, `oauth_api.py`, `connector_api.py`
and `gateway_reconcile.py` were read for module-level and per-app state. The scaling test in `python/tests/scale/`
runs several dashboards and proxies against one database; it covers the data plane's behaviour, not browser sessions
across replicas.

## What was and was not verified

- Verified by tests: `/api/live` and `/api/ready` (`test_dashboard_ready.py`, `test_dashboard_ready_pg.py`), the new
  rate-limit setting, the secrets entrypoint (`test_deploy_entrypoint.py`).
- Verified by `docker compose config`: the compose file parses with the documented variables.
- Not run: `docker compose up` with two dashboard replicas and the nginx template (no image was built: the Rust build
  needs several GB of disk that this machine did not have free).
