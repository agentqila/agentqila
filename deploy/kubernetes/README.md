# Kubernetes manifests

Plain manifests (applied with kustomize) for the same layout as `docker-compose.prod.yml`: proxy replicas, dashboard
replicas, exactly one `dashboard-live`, and an **external** Postgres. Nothing here installs a database or an ingress.

**Two ways to install.** These plain manifests, and the Helm chart in `deploy/helm/agentqila` (adds a migration hook,
NetworkPolicy, optional TLS Ingress, read-only root filesystem, ExternalSecret support). The operator guide for both is
`docs/deployment/kubernetes.md`; the audit behind them is `docs/deployment/kubernetes-audit.md`.

**Status (2026-12-14).** These manifests render (`kubectl kustomize`, 13 objects), pass kubeconform v0.6.7 `-strict`
against Kubernetes 1.32.2, and were accepted by a real 1.32.2 API server with `kubectl apply --dry-run=server -k` (a
throwaway kind cluster). They were **not** applied for real; the Helm chart was (install, upgrade, request through the
proxy, rolling restart under load). **CI validates neither**: `python/tests/test_helm_chart.py` renders and lints the
chart but skips where `helm` is not installed, which includes the current CI runners. No image is published.

| File | What |
|---|---|
| `namespace.yaml`, `kustomization.yaml` | namespace `agentqila`; `kubectl apply -k` |
| `configmap.yaml` | non-secret settings (`CC_*`); edit `CC_DASHBOARD_ALLOWED_HOSTS` and `CC_DASHBOARD_PUBLIC_URL` |
| `storage.yaml` | two ReadWriteMany claims: the proxy's key files, the dashboard's users file and signing secret |
| `proxy.yaml` | Deployment: probes `/__cc_live` and `/__cc_ready`, `terminationGracePeriodSeconds: 55` |
| `dashboard.yaml`, `dashboard-live.yaml` | Deployments: N ordinary replicas, and one `Recreate` replica for the live stream |
| `services.yaml` | `proxy` (8760), `dashboard` (8741), `dashboard-live` (8741) |
| `pdb.yaml` | `maxUnavailable: 1` for the proxy and the dashboard |
| `hpa.yaml` | proxy autoscaling on CPU (2 to 6 replicas, 60% of the 500m request) |
| `hpa-custom-metrics.example.yaml` | optional, not applied: scale on `cc_proxy_admission_inflight` |

## Before you apply

1. **Images.** Build `Dockerfile.proxy` and `Dockerfile.dashboard`, push them, and replace `REGISTRY/...:TAG` in
   `proxy.yaml`, `dashboard.yaml` and `dashboard-live.yaml`. No image is published.
2. **Database.** Create it and a login for the application (see `docs/postgres-ha.md`, `docs/deployment/customer-guide.md`).
   The first dashboard start needs rights to create tables and the tenant role (`aq db setup-roles`, once, with a
   privileged user).
3. **Secrets.** One Secret, `cc-secrets`, whose keys are the file names `deploy/prod/init-secrets.sh` writes. No value is
   in this repository; the manifests mount the Secret at `/run/secrets` and point the `*_FILE` variables at it (the same
   mechanism as the compose file; `deploy/docker/entrypoint.sh`):

   ```
   sh deploy/prod/init-secrets.sh                    # writes ./secrets/*; then set cc_dsn to your database's DSN
   kubectl create namespace agentqila
   kubectl -n agentqila create secret generic cc-secrets \
     --from-file=cc_dsn=secrets/cc_dsn --from-file=cc_secret_key=secrets/cc_secret_key \
     --from-file=cc_admin_password=secrets/cc_admin_password --from-file=cc_push_token=secrets/cc_push_token \
     --from-file=cc_encryption_key=secrets/cc_encryption_key --from-file=cc_vault_key=secrets/cc_vault_key \
     --from-file=cc_single_use_key=secrets/cc_single_use_key --from-file=cc_checkpoint_key=secrets/cc_checkpoint_key \
     --from-file=anthropic_api_key=secrets/anthropic_api_key --from-file=openai_api_key=secrets/openai_api_key
   ```

   (An external secrets operator or a sealed secret works as well: the name `cc-secrets` and the keys are what matter.)
   Every proxy replica must get the same keys, or it reports not ready (`docs/deployment/scale-out.md`).
4. **Storage class.** `storage.yaml` asks for ReadWriteMany. Set `storageClassName` for a class that supports it and file
   locks. A per-pod `emptyDir` would give each replica its own key files, which is the failure the scale-out guide
   describes. Not tested across nodes.
5. **Hosts.** Edit the ConfigMap. The dashboard refuses any `Host` it does not know (`CC_DASHBOARD_ALLOWED_HOSTS`).

## Apply

```
kubectl apply -k deploy/kubernetes
kubectl -n agentqila rollout status deploy/proxy deploy/dashboard deploy/dashboard-live
```

**First start: one proxy.** The proxy creates its own key files in the shared volume on first use, and two replicas
starting together can race (`docs/deployment/customer-guide.md`, "First start"). On a new install apply once with
`replicas: 1` in `proxy.yaml` and without `hpa.yaml` (comment it out of `kustomization.yaml`), wait until the proxy is
ready, then restore both and apply again. Also start the dashboard before the proxy on an empty database: the dashboard
creates the base tables (ordering note in the customer guide).

## What each choice rests on

- **Probes.** Proxy: `GET /__cc_live` (process up, never depends on the database) for liveness and startup, `GET
  /__cc_ready` for readiness (503 while draining, before the first shared tick, on a key mismatch). The kubelet reaches the
  pod by IP, and an IP literal passes the proxy's Host check (`docs/proxy-origin-guard.md`). Dashboard: readiness runs
  `healthcheck.py dashboard` inside the container (it sends an allowed `Host` to `/api/ready`); liveness is a TCP check, so
  a database outage takes pods out of rotation but does not restart them.
- **Grace period.** 55 s = `CC_DRAIN_S` 10 + `CC_DRAIN_INFLIGHT_S` 30 + about 15 s for the final flushes
  (`docs/proxy-shutdown.md`). A stream still open after the in-flight wait is ended with an error event in the client's
  format. To let longer streams finish, raise `CC_DRAIN_INFLIGHT_S` in the ConfigMap and the grace period with it.
- **dashboard-live is one pod.** The live stream, breakpoints and SSO exchange code are in one process's memory
  (`docs/deployment/dashboard-replicas.md`). Route `/api/events`, `/api/breakpoints/`, `/auth/oidc/` and
  `/api/auth/oidc/` to Service `dashboard-live` and everything else to `dashboard`, exactly as
  `deploy/nginx/cc.conf.template` does. It has no PodDisruptionBudget on purpose (it would block node drains).
- **Ingress.** Not included: it depends on your controller. Requirements the compose nginx shows: TLS; for the proxy host,
  no response buffering, a read timeout well above the longest stream (the proxy allows up to 3600 s), body size 64m,
  keep-alive to the Service, and retry on 503 (`replica_not_ready`) to another pod. **`CC_TRUSTED_PROXIES` is required:**
  set it in `configmap.yaml` to the ingress controller's pod addresses or CIDR. Without it the rate limiter keys on the
  ingress address, so all users share one per-address bucket and a single client can make the sign-in page and the API
  answer 429 for everyone. The manifest ships a placeholder that is not a valid address, so the pods refuse to start
  until you replace it. Set `CC_PROXY_ALLOWED_HOSTS` to the proxy's public name if you want the Host check on in shared mode.
- **Connections.** Each proxy replica uses about 19 database connections and each dashboard replica
  `CC_DASHBOARD_POOL`. `maxReplicas: 6` in `hpa.yaml` therefore needs at least 6 x 19 + 3 x 10 = 144 connections, under
  `max_connections` minus 20. Raise the limit or add a pooler before raising `maxReplicas`
  (`docs/postgres-ha.md` says which pooler mode is safe).
- **Resources.** Memory request and limit are the compose file's. The CPU request (500m proxy, 250m dashboard) is a guess that
  the CPU target divides by; there is no CPU limit. `docs/sizing.md` has what was measured.

## Autoscaling

`hpa.yaml` scales on CPU (needs metrics-server), 60% of the request, 2 to 6 replicas, scale-down one pod per two minutes
after a five-minute window (a scale-down ends streams after the in-flight wait). **CPU is a weak signal for this proxy**:
in the measurements (`docs/proxy-capacity.md`) a replica reached its plateau at 0.4 to 0.8 of a core, limited by waiting on
a process-wide compression lock and on the provider, not by CPU. Expect CPU-based scaling to react late. The thresholds
are starting points, not measured.

**Optional: scale on in-flight requests.** `/__cc_metrics` (`docs/proxy-metrics.md`) exports
`cc_proxy_admission_inflight` (gauge: requests admitted now), `cc_proxy_admission_limit` (the cap,
`CC_PROXY_MAX_INFLIGHT`, default 256) and a lock-wait histogram, `cc_proxy_compression_lock_wait_seconds`.
`hpa-custom-metrics.example.yaml` uses the first. It needs Prometheus and prometheus-adapter (or KEDA), none of which this
folder installs, and was not run. Steps:

1. Give the proxy a metrics token: `kubectl -n agentqila create secret generic cc-metrics --from-literal=token=<16+
   characters>` (the Deployment reads it as `CC_PROXY_METRICS_TOKEN`; without it only a loopback caller is served, and a
   scraper on another pod gets 403). Restart the proxy pods.
2. Scrape each pod's port 8760 path `/__cc_metrics` with `Authorization: Bearer <that token>`.
3. Expose `cc_proxy_admission_inflight` per pod through the adapter (a per-pod gauge needs no rate expression), delete
   `hpa.yaml`'s HPA (`kubectl -n agentqila delete hpa proxy`) and apply the example. The value 100 in it is a
   placeholder: pick it from your own `benchmarks/proxy_load` run.

A rate on the lock-wait histogram would be a better signal for large prompts (the measured limit there), but it needs an
adapter rule that computes it, and no threshold for it has been measured.
