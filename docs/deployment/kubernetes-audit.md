# Kubernetes deployment audit (2026-12-14)

Question: *can AgentQila be hosted in Kubernetes as a separate application, the way Confident AI can?*

Short answer before this audit: **partly.** There were plain kustomize manifests (`deploy/kubernetes/`) written from
the code and the compose file, but they said themselves that they had never run on a cluster, that neither image had been
built for them, that there was no migration step, and no Helm chart. This audit reads every manifest and Dockerfile
against how the code really starts, and lists what was right, what was risky and what was missing. The validation that
followed is in the "Validation record" section at the end, and the operator guide is `kubernetes.md`.

Sources read: `deploy/kubernetes/*`, `Dockerfile.proxy`, `Dockerfile.dashboard`, `dashboard/Dockerfile`,
`deploy/docker/entrypoint.sh`, `deploy/docker/healthcheck.py`, `proxy/cc_proxy.py` (`_bind_address`, `_resolve_dsn`,
`_handle_ready`, `_handle_live`, `_drain`, `main`, the signal handler), `python/context_compiler/migrations.py`,
`identity.py` (the `LISTEN cc_auth` listener), `cli.py` (`db migrate`), `scale.py` (`CC_REPLICA_ID`),
`docs/postgres-ha.md`, `docs/deployment/{scale-out,dashboard-replicas,customer-guide}.md`, and the analyses
`.superpowers/analysis/2026-12-13-scale-config-embedded.md` and `2026-12-14-architecture-flow.md`.

## How the code starts (what the manifests must match)

- **Proxy**: `python /app/proxy/cc_proxy.py` behind `entrypoint.sh`, which turns every `NAME_FILE` into `NAME` for
  `CC_PROXY_DSN`, `CC_METRICS_DSN`, `CC_SECRET_KEY`, `CC_ENCRYPTION_KEY`, `CC_VAULT_KEY`, `CC_SINGLE_USE_KEY`, provider keys
  and others (`CC_CHECKPOINT_KEY_FILE` is read by the proxy itself). Bind address is `CC_PROXY_HOST`, default
  `127.0.0.1`; the image sets `0.0.0.0`. Shared mode (`CC_INSTALL_MODE=shared`) refuses to start without a database,
  the native secret guard, tool access, budgets and the gateway profile, and does the first shared tick (key agreement,
  policy snapshot) **before** listening.
- **DSN naming**: the proxy reads `CC_PROXY_DSN` (else `cc.config.json`'s `metrics_dsn`); the dashboard and the CLI read
  `CC_METRICS_DSN`. Both are fed from the same secret file. Not a bug, but two names for one value.
- **Probes**: `GET /__cc_live` answers 200 whenever the process answers (never checks the database).
  `GET /__cc_ready` answers 503 with codes while draining, before the first shared tick, on a key mismatch, when the
  core binding is unusable or the upstreams file is invalid. `/__cc_status`, `/__cc_shutdown` and `/__cc_whoami` are
  **loopback only** (peer and Host), so they cannot be probes. The kubelet reaches the pod IP, and an IP literal passes
  the Host check.
- **Shutdown**: SIGTERM in shared mode marks the replica not ready, keeps serving `CC_DRAIN_S`, stops the listener,
  waits up to `CC_DRAIN_INFLIGHT_S` for in-flight requests, tells still-open streams, then runs the final flushes.
  `/__cc_shutdown?force=1` is the loopback-only manual equivalent; Kubernetes uses SIGTERM.
- **Dashboard**: `python -m context_compiler.dashboard --host 0.0.0.0` (default bind `127.0.0.1`). It refuses unknown
  `Host` headers, so a kubelet `httpGet` would get refused; readiness therefore runs `healthcheck.py dashboard`, which
  sends the first `CC_DASHBOARD_ALLOWED_HOSTS` entry to `/api/ready`.
- **Schema**: every `ensure_schema` runs at start unless `CC_SCHEMA_AUTO_MIGRATE=0`; concurrent starts serialize on a
  transaction-level advisory lock. `agentqila db migrate --apply` is the explicit step (reads `CC_METRICS_DSN`).
  The capability-governance migration (`catalog_store.apply_governance_migration`) is deliberately **not** part of
  either: it is owner-run, and until it runs the proxy logs "capability governance is observe but the database is not
  migrated ... deciding as before G1".

## Findings

Status: **ok** (matches the code), **risk** (works but has a sharp edge), **broken** (would not work as written),
**missing** (not provided).

| # | Item | Status | Evidence | Fix |
|---|---|---|---|---|
| 1 | Image build (`Dockerfile.proxy`, `Dockerfile.dashboard`) | ok | Both built on this machine (Docker 28.0.1): dashboard 7 m 26 s cold, proxy 2 m 44 s with the shared builder layer cached; CI's `docker` job also builds and runs them | none; publish images to a registry (no image is published) |
| 2 | `dashboard/Dockerfile` (legacy) | risk | Runs as **root**, installs Rust via `curl \| sh`, unpinned pip deps, Python 3.12 vs the project's 3.13, health check on `/api/ws-clients` with `curl`; nothing in compose, CI or k8s references it (only an old plan) | do not use for Kubernetes; delete or mark legacy (owner's call) |
| 3 | Non-root user | ok | Both images `useradd --uid 10001 cc`, `USER cc`; manifests `runAsNonRoot: true, runAsUser: 10001`; in the cluster `id` printed `uid=10001(cc)` | none |
| 4 | Read-only root filesystem | missing (kustomize) | kustomize manifests did not set `readOnlyRootFilesystem`; the code writes only under `HOME=/var/lib/cc` (volume) and `/tmp` (debug log off by default, under `/app/proxy` only if `CC_PROXY_DEBUG_LOG` names it) | Helm chart sets `readOnlyRootFilesystem: true` with an `emptyDir` on `/tmp`; verified in a cluster (`touch /app/x` refused, `/tmp` writable, all pods ready, requests served) |
| 5 | Proxy bind address | ok | image `ENV CC_PROXY_HOST=0.0.0.0`; kustomize relies on that default | chart sets `CC_PROXY_HOST=0.0.0.0` explicitly and the test asserts it is never loopback |
| 6 | Probes | ok | proxy: startup+liveness `/__cc_live`, readiness `/__cc_ready`; dashboard: TCP liveness, exec readiness via `healthcheck.py` (Host header). Matches the handlers | none; startup budget raised to 120 s in the chart (first shared tick happens before listening) |
| 7 | Graceful shutdown vs streams | risk | grace 55 s = `CC_DRAIN_S` 10 + `CC_DRAIN_INFLIGHT_S` 30 + 15; the proxy allows streams up to 3600 s, so a stream longer than ~40 s is **ended** (with an error event in the client's format) on every rollout and scale-down | chart computes the grace period from the two values; operators with long agent streams must raise `drainInflightSeconds` (and accept slower rollouts). Verified: 12 s requests survived a rolling restart, 0 errors |
| 8 | DSN / secret wiring | ok | `*_FILE` env + a Secret mounted at `/run/secrets` (mode 0440, fsGroup 10001), names match `entrypoint.sh`; `CC_PROXY_DSN_FILE` for the proxy, `CC_METRICS_DSN_FILE` for the dashboard | none; chart supports `existingSecret` and an optional `ExternalSecret`, never inline values |
| 9 | Required secrets and rotation | risk | `deploy/prod/init-secrets.sh` generates 64-hex keys. `CC_SECRET_KEY`, `CC_VAULT_KEY`, `CC_SINGLE_USE_KEY`, `CC_CHECKPOINT_KEY` must be identical on every replica (readiness reports a key mismatch otherwise). Rotating `CC_ENCRYPTION_KEY` makes vault values unreadable and rotating `CC_SECRET_KEY` invalidates sessions and tokens; there is no documented key-rotation procedure | document as "rotate = planned outage + re-issue tokens"; a real rotation path (dual keys) is product work |
| 10 | Migrations | missing | no Job or init container; the README said "start the dashboard before the proxy on an empty database" | chart: `pre-install,pre-upgrade` hook Job running `agentqila db migrate --apply`, pods then run with `CC_SCHEMA_AUTO_MIGRATE=0`. Verified in a cluster on install and upgrade (Job completed, 273 tables, version row `0.2.0-alpha.1`) |
| 11 | Rolling-upgrade order / OBO | risk | `docs/deployment/obo-entra-checklist.md`: upgrade **every** proxy replica before turning on act-as-the-caller; `maxUnavailable: 0, maxSurge: 1` means old and new replicas serve side by side during a rollout | guide states the rule; enable OBO only after `kubectl rollout status` reports done |
| 12 | Governance migration | risk | `apply_governance_migration` is outside `db migrate --apply`; logged at proxy start in the test cluster | stays owner-run (by design); guide lists it as a post-install step |
| 13 | HPA | risk | CPU-based, 2-6 replicas. CPU is a weak signal here (`docs/proxy-capacity.md`: replicas plateau at 0.4-0.8 core, limited by a process-wide compression lock and the provider). The custom-metrics example is untested | chart keeps CPU HPA (accepted by the API server; no metrics-server in the test cluster, so it never scaled on CPU, only to `minReplicas`) |
| 14 | PDB | ok | `maxUnavailable: 1` for proxy and dashboard, none for the single `dashboard-live` (would block drains) | chart renders a PDB only when a service can have > 1 replica (test-enforced) |
| 15 | Resources | ok / unmeasured under load | requests 500m/256Mi proxy, 250m/256Mi dashboard, limit 1Gi. Idle working set measured in the cluster (`memory.current`): proxy 106 MiB, dashboard 83 MiB, dashboard-live 84 MiB | keep; no load numbers exist, so limits are not validated under load |
| 16 | NetworkPolicy | risk (chart) / missing (kustomize) | none in kustomize | chart: one ingress policy per component, a **port allowlist, not isolation** (any source by default; `proxyFrom`/`dashboardFrom` to narrow; dashboard-live also admits the proxies). Egress not restricted (provider and DB addresses are unknown to the chart) |
| 17 | Ingress / TLS | missing | no Ingress; a non-loopback bind must sit behind TLS (`agentqila doctor --network --tls-terminated` is the doctor's declaration that a terminator exists; it is a doctor flag, not a runtime switch) | chart: optional Ingress that **refuses to render without `tls`**, with the live-stream paths routed to `dashboard-live` |
| 18 | Push token in clear text in-cluster | risk | proxy logs at start: "CC_DASHBOARD_PUSH_TOKEN is sent in clear text to ...-dashboard-live (plain http to another machine)" | NetworkPolicy limits who can reach dashboard-live; a mesh with mTLS or an https `CC_DASHBOARD_URL` removes it |
| 19 | `cc_auth` LISTEN through a pooler | risk | `identity.py` keeps one `LISTEN cc_auth`/`cc_snapshot` connection per replica; `docs/postgres-ha.md`: PgBouncer **transaction** mode breaks LISTEN, session advisory locks and the RLS scope (a security matter) | use session pooling or a direct connection; guide says so |
| 20 | Multi-replica shared state | risk | shared state goes through Postgres (`shared_sync.py`, one transaction every 0.9 s per replica, ~2 s staleness); `dashboard-live` must stay one pod (in-memory stream, breakpoints, SSO exchange); A2A push queue in memory | documented limits; `dashboard-live` is `Recreate`, 1 replica |
| 21 | Persistence (`storage.yaml`) | risk | two ReadWriteMany claims shared by every replica (proxy key files, dashboard users file + session secret); needs an RWX class with file locks (EFS, Azure Files, Filestore, CephFS). README: two proxies starting together on an empty volume can race on key files | chart keeps RWX by default and refuses more than one pod per volume (replicas, HPA `maxReplicas`, or dashboard + dashboard-live) without ReadWriteMany or with persistence off; `persistence.allowSingleNodeRWO` is the explicit single-node escape. Cross-node RWX not tested |
| 22 | `CC_TRUSTED_PROXIES` | ok | kustomize ships a non-address placeholder so pods refuse to start until set | chart refuses to render without `config.trustedProxies` |
| 23 | Replica id | ok | `CC_REPLICA_ID` unset gives a random `px_<16 hex>` per start; pod names can exceed its 48-character limit, so the chart does not map the pod name | none |
| 24 | Kustomize validity | ok | `kubectl kustomize` (kustomize v5.5.0) renders 13 objects; kubeconform v0.6.7 strict against Kubernetes 1.32.2: 13 valid; `kubectl apply --dry-run=server -k` accepted by a real 1.32.2 API server | none |
| 25 | Production gaps | missing | no published images, no registry, no load numbers, no backup automation, no partitioned telemetry tables, no Helm chart (before this change) | chart added; the rest are owner decisions or product work (see the guide) |

## Fix round after review (2026-12-14)

| Review item | Change | Status now | Verified by |
|---|---|---|---|
| ExternalSecret was a pre-install/pre-upgrade hook (deleted on each upgrade, owned Secret collected) | normal release resource; migrate Job mounts the Secret `optional`, fails fast with entrypoint.sh's message and retries (`backoffLimit` 4); guide: first install is two-phase unless the Secret is pre-created | ok, documented limit | test asserts no `helm.sh/hook*` annotation; kind run: Job failed with "CC_METRICS_DSN_FILE is set but /run/secrets/dsn cannot be read", then after creating the Secret `helm upgrade --install` migrated (273 tables) and all pods were ready |
| More than one pod on a ReadWriteOnce volume not refused | `fail` in proxy.yaml (replicas > 1 or HPA maxReplicas > 1) and dashboard.yaml (replicas > 1 or dashboard-live beside it) unless ReadWriteMany or `allowSingleNodeRWO` | ok | tests: RWO + replicas, RWO + HPA, RWO + 2 dashboards refused; allowed with the escape flag |
| Streams cut on rollouts (finding 7) | NOTES.txt warning when `drainInflightSeconds` < 600 stating the exact consequence (`proxy_shutting_down` event after drain + in-flight wait); prominent box in the guide's upgrade section; default kept at 30 | risk, documented | NOTES rendered on the kind install; test checks the template guard (NOTES needs a cluster to render in helm 3.17) |
| NetworkPolicy wording | values.yaml and guide say "port allowlist, not isolation", open egress, no demo-Postgres policy | risk, documented | tests assert one ingress-only policy per component on port `http` |
| Minors | values.yaml no longer claims the schema refuses empty `trustedProxies` (the template does); `ttlSecondsAfterFinished` on the Job; schema: top-level `additionalProperties: false`, container `capabilities.drop` must contain `ALL`; tests for seccomp, capabilities, probes never on `/__cc_status`/`/__cc_shutdown`/`/__cc_whoami`, `*_FILE` paths match the projected Secret keys, Ingress TLS and live-path routing, existing-secret names, ExternalSecret shape | ok | 23 passed |

Also fixed while there: `persistence.enabled=false` with dashboard-live enabled gave the two dashboard pods different
users files and session secrets; that combination is now refused too.

## Validation record

Tools (each downloaded into its own scratch directory, checksum verified against the project's published file, nothing
installed globally):

| Tool | Version | Checksum source | Result |
|---|---|---|---|
| kubectl (Docker Desktop's) | client v1.32.2, kustomize v5.5.0 | already on the machine | used for `kustomize` and the cluster |
| helm | v3.17.0 | `get.helm.sh/...zip.sha256sum` | `0625e514...bdc5` matched |
| kubeconform | v0.6.7 | release `CHECKSUMS` | `450a561a...77a3` matched |
| kind | v0.27.0 (node image `kindest/node` v1.32.2) | `kind.sigs.k8s.io/dl/v0.27.0/kind-windows-amd64.sha256sum` | `445ee426...0a3` matched |
| Docker | 28.0.1 (Docker Desktop, WSL2) | already on the machine | images built |

Static, kustomize (`deploy/kubernetes`):

```
kubectl kustomize deploy/kubernetes                          -> 13 objects
kubeconform -strict -summary -kubernetes-version 1.32.2      -> Valid: 13, Invalid: 0, Errors: 0, Skipped: 0
kubectl apply --dry-run=server -k deploy/kubernetes          -> all 13 "created (server dry run)" on kind v1.32.2
```

The kustomize manifests were **not** applied for real (their images, PVC classes and placeholder hosts are site
specific); they were server-dry-run only. The real-cluster run used the Helm chart, which carries the same probes,
grace period, secret wiring and layout; see the chart commit and `kubernetes.md` ("What is verified").
