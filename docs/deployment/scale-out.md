# Scale-out: running k proxy replicas

Run any number of proxy replicas against the same Postgres database and keys, behind any load balancer, and they give
the same answers as one. This page is for the operator: what to set, what to put in front, what the numbers are, and
what each replica does when the database is unreachable. Shared mode only: a single proxy on a loopback bind
(local mode) needs none of this and sees no new page, header or prompt.

Operator views: `GET /__cc_live` (process up) and `GET /__cc_ready` (for the balancer; also 503 `core_unavailable` when the native core is unusable), `GET /__cc_status` field `scale` (one replica), and the
dashboard's Account > Data plane (every replica).

## What the replicas share

All replicas must have:

- the same `CC_PROXY_DSN` (the shared database) and the same schema;
- the same keys: `CC_CHECKPOINT_KEY` (or `CC_CHECKPOINT_KEY_FILE`), `CC_VAULT_KEY`, the token secret, and
  `CC_SINGLE_USE_KEY` (unset: derived from the checkpoint key, which is then enough);
- a distinct `CC_REPLICA_ID` if you set one (`[a-z0-9_-]{1,48}`; unset: a random `px_...` id per start).

Each replica publishes an 8-hex fingerprint of each key (never the key) in `cc_dataplane_replica_state`. A replica
whose fingerprints differ from the **oldest live** replica's is not ready and answers proxied requests
`503 replica_misconfigured`, because tokens minted under one vault key cannot be restored by another. For a key
rotation drill set `CC_ALLOW_KEY_MISMATCH=1` on the replicas being rotated; status shows it.

What is shared: rate-limit windows and stream and subagent gauges (`cc_counter_windows`, `cc_counter_gauges`),
single-use gateway nonces and relay hop markers (`cc_single_use`), policy and catalog snapshots (pushed by
`NOTIFY`, with a 1 s version pull as the safety net), the budget ledger, checkpoint pins and record-once rows
(written through while the upstream call runs and read through on a miss), and the replica state rows. See
[data-map.md](../data-map.md) for the columns.

## Balancers

**Plain round-robin is correct.** No affinity is required for any answer to be right, and the scaling test uses a
per-request round-robin balancer. Affinity is an optimisation: hashing on the credential keeps one person's
conversations on one replica, which means fewer read-throughs from the database and exact guard pattern rules (loop
and no-progress detection counts per replica, so under round-robin a loop is detected after at most k times the
threshold). Hash on the header the client sends its token in (`x-api-key` or `Authorization`).

Health check: `GET /__cc_ready` answers 200 when the replica is serving and 503 with the failing check codes
otherwise (`draining`, `listener_unhealthy`, `policy_not_loaded`, `first_tick_pending`, `replica_misconfigured`).
Treat 503 as "take out of rotation", not as "restart".

nginx (round-robin, with the 503 from a replica that is not ready retried on another):

```nginx
upstream cc_proxy {
    server 10.0.0.11:8760 max_fails=2 fail_timeout=5s;
    server 10.0.0.12:8760 max_fails=2 fail_timeout=5s;
    server 10.0.0.13:8760 max_fails=2 fail_timeout=5s;
}
server {
    listen 443 ssl;
    location / {
        proxy_pass http://cc_proxy;
        proxy_next_upstream error timeout http_503;   # a replica_not_ready / draining replica is skipped
        proxy_http_version 1.1;
        proxy_buffering off;                          # streams
    }
}
```

nginx with header-hash affinity (optional; `consistent` keeps most people on their replica when one is added or
removed):

```nginx
upstream cc_proxy {
    hash "$http_x_api_key$http_authorization" consistent;
    server 10.0.0.11:8760;
    server 10.0.0.12:8760;
    server 10.0.0.13:8760;
}
```

HAProxy with active readiness checks, round-robin:

```haproxy
backend cc_proxy
    balance roundrobin
    option httpchk GET /__cc_ready
    http-check expect status 200
    default-server inter 1s fall 2 rise 2
    server px1 10.0.0.11:8760 check
    server px2 10.0.0.12:8760 check
    server px3 10.0.0.13:8760 check
```

HAProxy with header-hash affinity (hash the credential header; use `x-api-key` if your clients send that):

```haproxy
backend cc_proxy
    balance hdr(Authorization)
    hash-type consistent
    option httpchk GET /__cc_ready
    http-check expect status 200
    server px1 10.0.0.11:8760 check
    server px2 10.0.0.12:8760 check
    server px3 10.0.0.13:8760 check
```

## Readiness, rolling deploys and `replica_not_ready`

A replica is ready when its listener is healthy, a policy snapshot is loaded, its first shared tick has committed and
its keys agree with the oldest live replica's.

**`replica_not_ready` (HTTP 503, `Retry-After: 1`).** What it means: this replica has not yet confirmed, in a committed
shared tick, which keys the other replicas hold, so it cannot know it agrees with them, and it will not serve a
proxied request unchecked (a differently keyed replica would mint vault tokens nobody else can restore). It is
normal for a second or two after a start and clears by itself. What operators do: nothing for a start; keep the
replica out of rotation until `/__cc_ready` is 200 (the health checks above do this). If it stays longer than a few
seconds, the replica cannot reach the database or cannot commit its tick: check the database link, the replica's log
("First shared tick pending") and Account > Data plane. `replica_misconfigured` is the other refusal: the keys differ,
so fix the keys (or set `CC_ALLOW_KEY_MISMATCH=1` for a rotation drill).

**Drain.** On SIGTERM a replica turns not-ready at once, keeps serving for `CC_DRAIN_S` seconds (default 10, at most
300) so the balancer moves traffic, finishes in-flight requests (at most 30 s), runs its final flushes (budget,
counters, gauges to 0, checkpoint) and exits 0. Set the balancer's check interval and failure count so a drained
replica leaves rotation inside `CC_DRAIN_S`, and give the orchestrator a termination grace period of at least
`CC_DRAIN_S + 30 s`. Roll one replica at a time and wait for `/__cc_ready` 200 before the next.

## Behind a balancer: client addresses and the auth failure limiter

Every replica refuses an address (HTTP 429 `too_many_auth_failures`) for a minute after more than 20 of its own
credential failures in a minute (revoked, expired, unknown or ambiguous tokens), and until the end of the current
clock minute once more than 20 have been counted over all replicas. In shared mode the failure counts are shared:
each replica adds its failures to the shared counters (`auth_fail` scope, in a counter book of their own so failure
keys never crowd out quota and rate windows, keyed by a digest, never the address), so
k replicas apply **one** limit, not k. A replica blocks a key once it has counted one of that key's failures itself;
from then on its view includes the other replicas' failures within the counters' 2 s staleness.

What the limiter keys on:
- **`CC_TRUSTED_PROXIES` unset (default):** the TCP peer's address. Behind a balancer that is the balancer, so 21 bad
  tokens in a minute from anyone would refuse everyone behind it. **Set `CC_TRUSTED_PROXIES` whenever replicas sit
  behind a balancer or reverse proxy.**
- **`CC_TRUSTED_PROXIES=10.0.0.5,10.0.1.0/24`** (addresses or CIDRs of your balancers): a request whose TCP peer is one
  of them is keyed by the client address in `X-Forwarded-For` (the rightmost entry that is not itself a trusted
  proxy). Have the balancer set that header (nginx `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`,
  HAProxy `option forwardfor`). If a trusted peer sends no such header, the request is keyed **per credential**
  instead, so the balancer's own address is never one key for everyone. A peer that is not trusted is keyed by its
  own address and its `X-Forwarded-For` is ignored (it cannot pick someone else's key). List **only the balancers'
  own addresses**: a range that also covers client hosts lets such a client choose its key through the entries it
  writes itself. Entries may be bare addresses or `ip:port` / `[v6]:port`.

## Database links

Every Postgres connection a replica opens from its DSN (pool, listener, checkpoint store) gets TCP keepalives and a
user timeout: `keepalives=1 keepalives_idle=2 keepalives_interval=1 keepalives_count=3 tcp_user_timeout=5000`. A link
whose peer vanished without a reset (a dropped route, a half-open connection) is then noticed in about 5 s on Linux,
in line with the 5 s freshness bound. A setting your DSN already names is kept. libpq ignores `tcp_user_timeout` on
Windows and macOS and `keepalives_count` on Windows, where detection relies on keepalives alone (about 2 s + 10
probes x 1 s). `CC_PG_LINK_OPTIONS=0` leaves the DSN as given.

**Expired shared rows** are swept by one replica at a time every 10 s, in short transactions of their own after its
shared tick has committed (never while the tick holds its row locks): old counter windows, gauges of dead replicas,
old replica state rows, and expired gateway nonces / hop markers in batches of 5,000, at most 4 batches (stopping
once 150 ms have passed). That keeps up with about 2,000 inbound gateway requests per second.

## Connection budget

Each replica opens at most `CC_PROXY_POOL_MAX` (default 10) pooled connections, plus 1 for the snapshot listener,
4 for the checkpoint loaders, 1 for the checkpoint flusher's writer and 3 for the write-through writers (a
conversation always uses the same one): **19 by default**. At start the replica reads Postgres `max_connections` and the number of live replicas and sets
`pool_budget.state` in `/__cc_status` to `tight` (and logs a warning) when
`live x per-replica connections > max_connections - 20`. Fix it by raising `max_connections`, lowering
`CC_PROXY_POOL_MAX`, or putting a pooler in front of Postgres. The dashboard and your other clients need connections
too: the 20 is the headroom for them.

## Bounds

Every per-process structure the proxy, gateways and dashboard keep, its class, how stale it can be, and what it does
when the shared store is unreachable. The numbers are the ones the code implements and the scaling test measures
(sync tick 0.9 s, a replica is live for 5 s after its last heartbeat, access gate 5 s, shared deadlines 250 ms).

| Structure (module) | Class after this slice | Staleness / bound | Store down |
|---|---|---|---|
| Token facts cache (`identity.WorkspaceTokenResolver`) | per-replica cache + push invalidation (exists) | revoke: next request after ack, all live replicas; TTL ≤ 60 s | listener unhealthy > 5 s → look up every request; DB down → 503 (closed) |
| Policy / catalog snapshots (`PolicyCache`, `SnapshotCache`, `_ToolSnapshotCache`) | function of versioned snapshot via `SnapshotHub` | push ≤ 0.2 s typ., pull ≤ 1 s, gate p95 ≤ 2 s | unconfirmed > 5 s → deny 503 (SO13) |
| Guard settings, rules, stops (`GuardLoader`) | snapshot via hub | ≤ 2 s (was 5 s) | keep last, fail open (guard rule) |
| Guard spend / turn bases | shared via recorded runs, 1 s refresh | ≤ 2 s + in-flight | stale; spend limits use last base (open, as today) |
| Guard pattern state (loops, no progress, cache-loss, turn-sticky edits) | per replica (stated) | detection ≤ k × threshold under round-robin | n/a |
| `max_concurrent_subagents` | shared gauge `guard_subagents` | ≤ 2 s | local share (SO8) |
| Budget book (`BudgetSync`) | shared ledger (exists), now a tick participant | ≤ 2 s; overshoot ≤ in-flight + 2 s × rate | stale after 5 s → `cost_rules_fail` |
| Workspace rpm / streams quotas | shared window / gauge (new) | ≤ 2 s; over-admission ≤ 2 s × rate | local share |
| Runtime route rate limits (`runtime_api.RateLimiter`) | shared window `rt_route` | ≤ 2 s | local share |
| Dashboard access rate limits (`access.py`) | per process (dashboard is one replica, SO26); several replicas: [dashboard-replicas.md](dashboard-replicas.md) (`CC_DASHBOARD_RATE_LIMIT_PER_MIN`) | n/a | n/a |
| Gateway nonces, hop markers (`gateway_inbound.SingleUse`) | shared row, insert-if-absent | exact (0 replays) | refuse 503 (closed) |
| Gateway inbound / upstream snapshots and secrets (TTL 30 s) | snapshot via hub + `cc_auth` callback (exists) | ≤ 2 s | as today (closed) |
| MCP sessions (`cc_mcp_sessions` + 30 s cache) | shared row (exists); cache checks workspace (SO24) | dropped on invalidate | `SessionStoreUnavailable` (closed, exists) |
| MCP probe cache | per replica, keyed (org, server) — health only | retry 3 s | n/a |
| Result cache, checkpoint pins | per replica cache + shared rows, write/read-through | next sequential request exact | cold start (open) |
| Record-once (`SeenBook`) | per replica + shared rows, write/read-through | next sequential request exact | duplicates possible, counted |
| PII vault | shared rows (exists), workspace-prefixed key | exact | as today |
| Telemetry / content queues (`PostgresSink`, `DashboardPusher`) | per replica, per-workspace sub-queues | flush 1 s | bounded drop, per workspace, counted |
| Live stream (`SSEManager`) | dashboard, filtered per subscriber | push 1 s | events dropped (counted) |
| Runtime leases, hosts, charges | shared rows (exists) | exact | as embedded plan |
| Replica membership | shared rows (exists + state table) | heartbeat 2 s, live = 5 s | listener unhealthy → status |
| A2A agent registrations, approved digests (snapshot kind `a2a`) | function of snapshot via `SnapshotHub` | push ≤ 0.2 s, pull ≤ 1 s | unconfirmed > 5 s → refuse 503 `a2a_policy_unavailable` |
| A2A card probe cache | per replica, keyed (org, agent) | ≤ `probe_ttl_s` (60 s default) detection window | probe failure → `agent_unavailable` |
| A2A task / context mappings, task counters | shared rows | exact | refuse 503 `a2a_store_unavailable` |
| A2A delegation tickets | shared rows + per-replica cache | end of task → refused ≤ 5 s; revocation → next request (epoch re-check) | refuse (closed) |
| A2A per-caller rate | shared window `a2a_rpm` | ≤ 2 s | local share (SO8) |
| A2A open tasks per caller | counted from rows in the creating transaction | exact | refuse |
| A2A handoff replay | shared single-use `handoff` | exact | refuse 503 |
| A2A push configs | shared rows | exact | push methods 503; webhooks 503 (upstream retries) |
| A2A push delivery queue | per replica, in memory (1,024, drop oldest, counted) | at-least-once, ≤ 3 retries, lost on restart | n/a |
| A2A stream carry windows | per stream, in the gate | per connection | n/a |

### What the table means in practice

- **Level changes during an outage.** With the store healthy, a client that sends its next request after it has
  received the previous response's headers gets byte-identical bytes from any replica. With the store down, requests
  stay 200 and start cold, and the bytes recover after the link returns **for items whose compression level and task
  did not change during the outage**. An item first compiled during an outage at different parameters on two
  replicas keeps two results (each replica's own result cache wins over the store) and alternates bytes, which costs
  provider cache hits and nothing else, until that entry is evicted or the replica restarts. The store keeps the first
  writer's pin.
- **Record-once refresh.** Record-once rows ("this piece was already recorded") are refreshed on every request while
  more than one replica is live: with items missing on the replica in the same read as their pins, otherwise in a
  read of their own (one small statement; a short turn that adds no compilable item still sees what the other
  replica recorded). Sequential conversations are exact on any replica; duplicates are possible only when two
  replicas serve the same conversation at the same moment, and they are counted.
- **Single-use is exact.** A gateway nonce or relay marker is admitted only if the shared store inserted it. If the
  store is down or slow (250 ms), the request is refused `503 attribution_unavailable`; it is never admitted twice.
- **Counters and quotas with the store down.** After 5 s without a successful read, each replica enforces its share
  (the limit divided by the live replicas at its last read, at least 1), so a limit smaller than the live count
  admits one request per replica: over-admission during an outage is at most `live - 1` above the limit for such
  limits. Status shows `counters.mode: degraded` (`shared` when healthy, `local` before the first read).
- **Budgets** follow the organisation's `cost_rules_fail` setting after 5 s without a ledger sync (open: keep serving
  on the last base; closed: refuse).
- **Access** fails closed: revocation reaches every live replica before the revoke call returns; with the listener
  unhealthy for more than 5 s every request is looked up in the database, and with the database down requests get 503.

### Visibility of costs and events without a workspace

Rows that are not tied to a workspace (a request made without a workspace token where the organisation allows it, a
run with no assignment, a cost or event with no run) are visible only to org-wide admins of the default organisation,
in Account views and in the dashboard's live stream. A workspace member never sees them, and an admin of another
organisation never does. A subagent run counts under its **root run's** workspace for budgets, quotas, rows and events,
so a subagent started in one workspace cannot move cost or events into another.

## Operator views

`GET /__cc_status` returns, in shared mode, a `scale` object for that replica:

```json
{"scale": {"replica_id": "px_...", "live_replicas": 3, "ready": true, "checks": [],
  "snapshot": {"catalog": {"version": 41, "age_s": 0.3}, "a2a": {"version": 7, "age_s": 0.3}},
  "sync": {"last_age_s": 0.4, "lag_ms": 12, "errors": 0},
  "counters": {"mode": "shared", "keys": 14},
  "single_use": {"held": 2, "unavailable": 0},
  "checkpoint_sync": {"mode": "auto", "readthrough": 30, "writethrough_late": 0},
  "keys": {"checkpoint": "a1b2c3d4", "vault": "e5f6a7b8", "single_use": "c9d0e1f2", "mismatch": []},
  "pool_budget": {"state": "ok", "max_connections": 100, "live": 3, "per_replica": 19}}}
```

It holds numbers, codes and key fingerprints only. In local mode `scale` is `null`.

The A2A gateway's agent rows and cards are the snapshot kind `a2a` (`/__cc_status.snapshots.kinds.a2a` too): an agent
or card write on any replica, including a quarantine, moves it. Every replica needs the same `CC_A2A_SIGNING_KEY`,
`CC_A2A_PAIRWISE_KEY`, `CC_ENCRYPTION_KEY` and handoff key file. These keys are not yet in the fingerprint comparison,
so a mismatch is not reported as `replica_misconfigured` (see [a2a-gateway.md](../a2a-gateway.md#several-replicas)).

Account > Data plane (org admins; `GET /api/account/dataplane`, 403 to anyone else) lists every replica seen in the
last day: live or silent, ready or not, heartbeat age, the policy snapshot versions it has seen, last sync age, lag,
sync errors and key fingerprints, and names the keys that differ from the oldest live replica's. If replicas disagree on
a snapshot version for more than a few seconds, or one shows sync errors that keep growing, look at that replica's
database link first.
