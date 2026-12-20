# Running AgentQila on Kubernetes

For a platform engineer installing a shared (team) AgentQila on a cluster. It covers two install paths: the Helm chart
in `deploy/helm/agentqila`, and the plain kustomize manifests in `deploy/kubernetes`. The findings behind every choice
are in [kubernetes-audit.md](kubernetes-audit.md).

> **What is verified and what is not (2026-12-14)**
>
> | Check | How | Result |
> |---|---|---|
> | Both images build | `docker build -f Dockerfile.proxy` / `Dockerfile.dashboard` (Docker 28.0.1) | built (CI's `docker` job also builds and runs them) |
> | Kustomize renders and is schema-valid | `kubectl kustomize` (v5.5.0) + kubeconform v0.6.7 `-strict`, Kubernetes 1.32.2 | 13/13 valid |
> | Kustomize accepted by an API server | `kubectl apply --dry-run=server -k` on kind v0.27.0 / Kubernetes 1.32.2 | accepted; **not applied for real** |
> | Chart lints and renders, invariants hold | `python/tests/test_helm_chart.py` with helm v3.17.0, 7 value sets | 18 passed (skips without helm, which includes CI today) |
> | Chart is schema-valid | kubeconform `-strict`, Kubernetes 1.32.2, 5 value sets | all valid |
> | Chart on a real cluster | kind, one node, Kubernetes 1.32.2: `helm install` and `helm upgrade`, throwaway Postgres pod, fake upstream | migration Job ran on install and upgrade; all pods ready; `/__cc_ready` 200; a request through the proxy Service reached the upstream (200); two rolling restarts under load: 5308/5308 and 28/28 (12 s in-flight) requests succeeded; read-only root filesystem works; HPA object accepted |
>
> **Not verified:** a multi-node cluster; ReadWriteMany storage across nodes (the test used one node with ReadWriteOnce);
> NetworkPolicy enforcement; CPU-driven autoscaling (no metrics-server, so the HPA only held `minReplicas`); Ingress and
> TLS (no controller installed); the ExternalSecret path (no operator); act-as-the-caller (OBO); streaming responses;
> any managed Kubernetes or managed Postgres; load beyond one client pod. **No load numbers exist** for this product.
> No image is published: you build and push both.

## Is this "a separate application on Kubernetes"?

Yes, with the limits stated here. AgentQila runs as three Deployments plus an external Postgres, installed with one
`helm install`. It is not a SaaS: you run it in your cluster, against your database, with your provider keys.

## Architecture

```
                     clients (Claude Code, SDKs, agents)           browsers
                              |  HTTPS                                |  HTTPS
                     +--------v----------------- Ingress / LB (TLS) --v---------------------+
                     |  proxy host: /*            dashboard host: /api/events, /api/breakpoints/,
                     |                                            /auth/oidc/, /api/auth/oidc/ -> live; /* -> dashboard
                     +--------+---------------------------+-------------------+--------------+
                              |                           |                   |
                   Service <rel>-proxy :8760    Service <rel>-dashboard  Service <rel>-dashboard-live
                              |                           |  :8741            |  :8741
                 +------------v-----------+   +-----------v--------+   +------v------------------+
                 | proxy  x N (HPA 2..6)  |   | dashboard x N      |   | dashboard-live x 1      |
                 | /__cc_live /__cc_ready |   | /api/ready (exec)  |   | Recreate, never 2       |
                 +--+---------+------+----+   +---------+----------+   +------------+------------+
                    |         |      +---- live events (push token, http) --------->|
                    |         |                         |                           |
     provider API <-+   +-----v-------------------------v---------------------------v-----+
     (CC_UPSTREAM)      |  Postgres (external): telemetry, identity, LISTEN cc_auth,       |
                        |  shared tick every 0.9 s per proxy replica                       |
                        +------------------------------------------------------------------+
   PVC <rel>-proxy-state (RWX): proxy key files      PVC <rel>-dashboard-state (RWX): users file, session secret
   Job <rel>-migrate-<revision>: `agentqila db migrate --apply`, Helm pre-install / pre-upgrade hook
```

## Prerequisites

| Need | Notes |
|---|---|
| Kubernetes 1.27 or newer | tested on 1.32.2 |
| Helm 3 (chart path) or kubectl with kustomize | helm v3.17.0, kubectl v1.32.2 tested |
| A registry | build `Dockerfile.proxy` and `Dockerfile.dashboard` from the repository root and push both (no published image) |
| Postgres 14+ | managed or operator-run; see "Postgres" below |
| A ReadWriteMany storage class with file locks | EFS, Azure Files, Filestore, CephFS, NFS with locking. Only needed for more than one replica per service |
| An ingress controller or load balancer that terminates TLS | the chart's Ingress refuses to render without `tls` |
| metrics-server | for the CPU HPA |

## Secrets

The chart never creates a Secret with values. Create one Secret (default name `cc-secrets`) whose keys are the file names
`deploy/prod/init-secrets.sh` writes:

```
sh deploy/prod/init-secrets.sh          # writes ./secrets/*; then put your DSN in secrets/cc_dsn
kubectl create namespace agentqila
kubectl -n agentqila create secret generic cc-secrets \
  --from-file=cc_dsn=secrets/cc_dsn --from-file=cc_secret_key=secrets/cc_secret_key \
  --from-file=cc_admin_password=secrets/cc_admin_password --from-file=cc_push_token=secrets/cc_push_token \
  --from-file=cc_encryption_key=secrets/cc_encryption_key --from-file=cc_vault_key=secrets/cc_vault_key \
  --from-file=cc_single_use_key=secrets/cc_single_use_key --from-file=cc_checkpoint_key=secrets/cc_checkpoint_key \
  --from-file=anthropic_api_key=secrets/anthropic_api_key --from-file=openai_api_key=secrets/openai_api_key
```

Or let the External Secrets Operator create it: `secrets.externalSecret.enabled=true`, a `secretStoreRef`, and one
`remoteKeys` entry per key. The ExternalSecret is a normal release resource (not a hook, so an upgrade never deletes it
and the Secret it owns). **With external secrets the first install is two-phase unless the Secret already exists:** the
pre-install migration Job runs before the ExternalSecret is created. The Job mounts the Secret as optional, so it fails
fast with `entrypoint: CC_METRICS_DSN_FILE is set but /run/secrets/dsn cannot be read`, retries `migrations.backoffLimit`
times, and the install fails. Either pre-create the Secret (or the ExternalSecret) before `helm install`, or install
with `--set migrations.enabled=false`, wait for the Secret, then `helm upgrade` with migrations on. Upgrades are
single-phase (the Secret already exists). This failure-then-retry path was run on a kind cluster: the Job failed with
that message, and after the Secret was created `helm upgrade --install` migrated and all pods became ready.

- `cc_secret_key`, `cc_vault_key`, `cc_single_use_key`, `cc_checkpoint_key` must be **the same on every replica**;
  a replica with different keys stays not ready.
- **Rotation is a planned outage today.** Changing `cc_encryption_key` makes stored vault values unreadable; changing
  `cc_secret_key` invalidates dashboard sessions and workspace tokens (re-issue them). There is no dual-key rotation.
- The metrics bearer token (for a Prometheus on another pod) goes in its own Secret: `secrets.metricsTokenSecret`.

## Install with Helm

```
helm install aq deploy/helm/agentqila -n agentqila \
  --set image.registry=registry.example.com/agentqila --set image.tag=0.2.0 \
  --set 'config.trustedProxies={10.0.0.0/16}' \
  --set 'config.dashboardAllowedHosts={cc.example.com}' --set config.dashboardPublicUrl=https://cc.example.com \
  --set persistence.storageClassName=efs-sc \
  --set ingress.enabled=true --set ingress.className=nginx \
  --set ingress.dashboardHost=cc.example.com --set ingress.proxyHost=cc-proxy.example.com \
  --set 'ingress.tls[0].secretName=cc-tls' --set 'ingress.tls[0].hosts={cc.example.com,cc-proxy.example.com}'
kubectl -n agentqila rollout status deploy/aq-agentqila-proxy deploy/aq-agentqila-dashboard deploy/aq-agentqila-dashboard-live
```

The chart refuses to render without `image.tag` and `config.trustedProxies` (the ingress controller's pod CIDR: without
it every user shares one rate-limit bucket). `values.yaml` documents every value; `values.schema.json` checks them.

Useful switches: `autoscaling.enabled=false` + `proxy.replicas=N`; `dashboardLive.enabled=false` (no live views);
`networkPolicy.proxyFrom` / `dashboardFrom` to narrow who can connect (the NetworkPolicy is a **port allowlist, not
isolation**: by default any source may reach the service ports and egress is fully open; there is no policy for the demo
Postgres; enforcement needs a CNI that implements NetworkPolicy and was not tested); `persistence.allowSingleNodeRWO=true`
lets several pods share a ReadWriteOnce volume on a single-node cluster (otherwise more than one pod requires
ReadWriteMany and the chart refuses to render); `proxy.extraVolumes` + `config.extraEnv` for a
`CC_PROVIDERS_FILE` (docs/providers.md) or a CA bundle; `migrations.ownerDsnKey` when DDL needs a different role.

**Trial only:** `--set demoPostgres.enabled=true` adds one Postgres pod on an `emptyDir`, labelled
`agentqila.dev/not-for-production`. All data is lost when that pod goes. With it the migration hook is skipped (the
database does not exist yet when hooks run) and the pods build the schema at start. Add a `demo_postgres_password` key to
the Secret and point `cc_dsn` at `postgresql://agentqila:<password>@aq-agentqila-demo-postgres:5432/agentqila`.

## Install with kustomize

`deploy/kubernetes/README.md` has the steps: edit the image names, the ConfigMap (`CC_TRUSTED_PROXIES`, hosts) and the
storage class, create `cc-secrets`, `kubectl apply -k deploy/kubernetes`. Differences from the chart: no migration step
(start the dashboard first on an empty database, or run `agentqila db migrate --apply` yourself), no NetworkPolicy, no
Ingress, no read-only root filesystem.

## Postgres

| Option | When | Notes |
|---|---|---|
| Managed (RDS, Cloud SQL, Azure Database) | production | simplest; set `max_connections` for the budget below |
| Operator-run (CloudNativePG, Crunchy, Zalando) | production in-cluster | point `cc_dsn` at the read-write Service |
| `demoPostgres` | a trial | NOT FOR PRODUCTION |

**Connection budget:** about `proxyPoolMax + 9` per proxy replica plus `dashboardPool` per dashboard replica. At the
defaults with `maxReplicas: 6`: 6 x 19 + 3 x 10 = 144, which must stay below `max_connections` minus 20.

**Poolers: no PgBouncer transaction mode.** Each proxy holds a `LISTEN cc_auth` / `cc_snapshot` connection, background
jobs use session advisory locks, and the row-level-security scope is set per connection. Transaction pooling breaks all
three, and the last one is a security issue (one request's workspace scope can leak to another). Use session pooling or a
direct connection ([postgres-ha.md](../postgres-ha.md)).

## TLS and ingress

The proxy and dashboard listen on plain HTTP inside the pod; TLS ends at the Ingress or load balancer. For the proxy host
the controller needs: no response buffering, a read timeout above your longest stream (the proxy allows up to 3600 s), a
64m body limit and retry on 503 `replica_not_ready`. The four live-stream paths must reach `dashboard-live` (the chart's
Ingress does this). Run `agentqila doctor --network --tls-terminated` to declare the terminator in the doctor's report.
The proxy's push of live events to `dashboard-live` is in-cluster plain HTTP with a bearer token (the proxy logs a
warning); the NetworkPolicy limits who can reach that pod, and a service mesh with mTLS removes the exposure.

## Upgrades

> **Rollouts cut long streams.** On SIGTERM a proxy pod goes not-ready, serves `drainSeconds` (10) more, waits up to
> `drainInflightSeconds` (30) for in-flight requests, then sends every SSE stream still open one `proxy_shutting_down`
> error event and closes it; the kubelet kills the pod at the grace period. With the defaults any stream older than
> about 40 s is cut on **every** upgrade, rolling restart and HPA scale-down. The proxy allows streams up to 3600 s.
> If your agents hold long streams, raise `config.drainInflightSeconds` (up to 3600; the grace period follows), and accept
> that each pod then takes that long to roll. The chart prints this warning after install while the value is below 600.

1. Build and push the new images; `helm upgrade` with the new `image.tag`.
2. The migration Job runs **before** any new pod (pre-upgrade hook). If it fails, the upgrade stops and the old pods keep
   serving. Then the Deployments roll: `maxUnavailable: 0, maxSurge: 1`; old and new proxies serve side by side for a
   while, so a schema change must work for both (the project's migrations are additive).
3. **Act as the caller (OBO):** upgrade every proxy replica first, wait for `kubectl rollout status` to finish, and only
   then switch any server to Act as the caller ([obo-entra-checklist.md](obo-entra-checklist.md)). An older replica
   ignores `credential_mode`.
4. Capability governance has its own owner-run migration (`catalog_store.apply_governance_migration`), not part of
   `db migrate --apply`. Until it runs, the proxy logs "capability governance is observe but the database is not
   migrated" and decides as before.
4a. **Tenant policies of new tables are part of `db migrate --apply`.** After the schema, the migration Job runs the
   same step as `agentqila db setup-roles` (`rls.ensure_roles`): the tenant policies, FORCE row-level security and
   grants of every tenant table, including those a release adds (the prompt registry's `cc_prompt_state`,
   `cc_prompt_events`, `cc_prompt_archive`, for example). It is idempotent and only reads when everything is in place,
   so re-running the Job is safe, and a new dashboard on an upgraded database finds its policies already there: with a
   least-privilege application role that may not run DDL, it starts without a separate `setup-roles` run. If the
   application's login role differs from the Job's, pass it (`--app-role <role>` or `CC_APP_ROLE`) so the helper
   functions belong to it. A Job that cannot create `cc_tenant` (no CREATEROLE) on a database that has none yet skips
   this step and says so; a shared-mode dashboard then still names `setup-roles` when it refuses to start.
5. **Streams and rollouts:** SIGTERM makes a proxy not ready, it serves `drainSeconds` more, then waits up to
   `drainInflightSeconds` for in-flight requests; the grace period is the sum plus a margin. A stream longer than that is
   ended with an error event. Raise `config.drainInflightSeconds` if your agents hold long streams.

## Scaling: what to expect

- **Proxy**: Python with a thread per connection under one GIL. Heavy compression is about 25 ms per large payload, so a
  replica handles roughly 40 large compressions per second per core, more for pass-through. Scale out with replicas.
  CPU is a weak HPA signal (replicas plateau at 0.4-0.8 core on a lock and on the provider); the custom-metrics example
  (`deploy/kubernetes/hpa-custom-metrics.example.yaml`, on `cc_proxy_admission_inflight`) is untested.
- **Coordination is Postgres.** Each replica runs one sync transaction every 0.9 s (budgets, counters, replica state);
  data across replicas is up to about 2 s stale. Expect trouble around 10-20 replicas or 10k+ active budget keys.
- **Telemetry tables are not partitioned**; retention is a batched DELETE. Plan for vacuum pressure at tens of millions
  of rows.
- **`dashboard-live` is one pod**, by design; it has no failover.
- **There are no published load numbers.** Measure with `benchmarks/proxy_load` before committing to a size. Idle working
  sets measured in the test cluster: proxy 106 MiB, dashboard 83 MiB (requests 256Mi, limits 1Gi).

## Backup and restore

Back up Postgres (your provider's snapshots, or `scripts/backup_restore.py`, which is `pg_dump -Fc` plus the key files)
**and** the two state volumes, or keep every key in the Secret so the volumes hold nothing you cannot recreate. The PVCs
carry `helm.sh/resource-policy: keep`, so `helm uninstall` leaves them. Procedure and restore drill:
[customer-guide.md](customer-guide.md), section 7.

## Observability

- Prometheus: `GET /__cc_metrics` on each proxy pod with `Authorization: Bearer <metricsTokenSecret token>`
  ([proxy-metrics.md](../proxy-metrics.md)).
- OpenTelemetry: `deploy/observability/otel-collector.yaml` (collector config) and `docker-compose.lgtm.yml` (a local
  Grafana stack) show the export settings; run the collector as your cluster's usual collector Deployment and set the
  OTel export variables through `config.extraEnv` (non-secret) and the Secret (headers with credentials).

## Troubleshooting

| Symptom | Likely cause | Check |
|---|---|---|
| `helm template` fails: `config.trustedProxies is required` / `image.tag is required` | values not set | set them |
| Proxy pod restarts at start, log "Shared mode needs a database" | `cc_dsn` missing or wrong key name | `kubectl get secret cc-secrets -o jsonpath='{.data}'` key names |
| Pod `CreateContainerConfigError` / exit 78 | a `*_FILE` points at a missing Secret key | `secrets.keys` vs the Secret |
| Proxy Running but not Ready, `/__cc_ready` lists `replica_misconfigured` (a key mismatch) | replicas got different keys (per-pod `emptyDir`, or a changed Secret) | RWX volume; same Secret for all |
| Dashboard not Ready, `schema_missing` | migration Job did not run (kustomize, or `migrations.enabled=false`) | `agentqila db migrate --apply` |
| Migration Job failed, upgrade aborted | DSN role lacks DDL rights, or the database is newer than the image | `kubectl logs job/<rel>-migrate-<rev>`; `migrations.ownerDsnKey` |
| Every user gets 429 | `trustedProxies` does not cover the ingress pods | set the controller's pod CIDR |
| Dashboard answers 400 / refuses Host | name not in `dashboardAllowedHosts` | add it |
| 401 `credential_required` / `client_provider_key` | no workspace token, or a provider key sent instead | issue a workspace token in the dashboard |
| Every request refused `unsupported_provider` | `CC_UPSTREAM` host not in the provider table | add a profile with `CC_PROVIDERS_FILE` |
| Streams cut during rollouts | stream longer than the drain window | raise `drainInflightSeconds` |
| Live views empty | `dashboardLive.enabled=false`, or NetworkPolicy blocks the proxies' push | check `dashboard-live` reachability |
| Auth changes slow to apply / listener errors | PgBouncer in transaction mode | session mode or direct connection |
| Proxy not Ready, `listener_unhealthy` | the `LISTEN cc_auth` connection is down (pooler, network policy to the DB) | direct DB connection |
| HPA shows `<unknown>` | no metrics-server | install it |

## Open decisions for your environment

Cloud provider and managed Kubernetes, ingress controller, image registry, secrets manager (External Secrets backend),
RWX storage class, and managed versus operator-run Postgres are site choices; the chart has a value for each and
assumes none.
