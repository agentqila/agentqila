# Sizing the proxy

**Read this first.** Every number below is copied from [proxy-capacity.md](proxy-capacity.md), measured on **one
shared Windows laptop** (Intel Core i7-12650H, 10 cores / 16 logical, 31.7 GB RAM, Windows 11 Home, antivirus on, other
work running: system CPU 35-40% busy during almost every cell), Python 3.12, the proxy in no-database local mode against
a stub provider that answers in 50 ms, load generator on the same machine, 7 s per cell, two repeats. **No Linux run
exists. No run on dedicated hardware exists. No run with Postgres recording, a real provider, TLS, nginx, or a
Kubernetes pod exists.** Nothing here is extrapolated: where the measurement is missing the table says so. Use it to
choose a starting point for your own test, not to promise capacity.

## What was measured (one replica, after connection reuse)

Ranges are the min-max of the repeats, from the "Connection reuse: before and after" table and the diagnostic runs.

| Workload | Concurrency | Requests/s, 1 replica | p50 (ms) | Proxy CPU (cores) | Notes |
|---|---|---|---|---|---|
| Short prompt, non-streaming | 1 | 15.5 (14.7-16.3) | 60.5 | 0.12 | the stub alone takes 51.5 ms: about 9 ms added at p50 |
| Short prompt, non-streaming | 16 | 113 (107-119) | 129 | 0.84 | |
| Short prompt, non-streaming | 64 | 110 (103-116); other runs 92-116 | 570 | 0.81 | plateau: queueing inside the process |
| Short prompt, streaming | 64 | 56 (55-57) | 1328 | 0.56 | one connection per stream; plateau unchanged by connection reuse |
| 142 KB tool-heavy prompt, non-streaming | 1 | 8.6 (8.4-8.7) | 102 | 0.24 | |
| 142 KB tool-heavy prompt, non-streaming | 16 | 23.6 (21.7-25.6) | 700 | 0.70 | |
| 142 KB tool-heavy prompt, non-streaming | 64 | 30.7 (30.0-31.4); other runs 27-34 | 2708 | 0.63 | limit is the compression lock: about 40 ms held per request, so about 25 per second per process |
| 142 KB tool-heavy prompt, streaming | 64 | 25.6 (23.9-27.3) | 3544 | 0.67 | |

Other measured facts:

- **Added latency** (proxy p50 minus direct-to-stub p50, one replica, unloaded): about 9 ms for a short prompt after
  connection reuse (about 22 ms before). For a 142 KB prompt it was +41 to +79 ms at p50 before connection reuse and
  was not re-derived after it. The first report notes these are noisy; re-measure the overhead on real hardware.
- **Proxy CPU per request:** about 7.5 ms for a short request, 20-30 ms for a 142 KB tool-heavy one (as measured; it
  includes parsing and scanning the body).
- **Memory:** about 90 MB resident for a warm idle replica, about 140 MB after large prompts. Memory per in-flight
  request was **not** measured, and the admission cap (`CC_PROXY_MAX_INFLIGHT`, default 256) was never reached in the
  runs (concurrency stopped at 64).
- **Two replicas**, concurrency 64: short prompts 141 (117-166) req/s against 99 (92-106) for one; 142 KB prompts 44
  (41-47) against 32.5 (31-34). About 1.4 times, not 2. The report could not identify what limited the second
  replica; the machine had other load.
- **Errors:** none in any cell of any run.

## Reading it for a first estimate

- A short-prompt replica passed on the order of 100 req/s on that machine and a tool-heavy 140 KB one on the order of 25-30.
  Those are the numbers to compare against your own hardware, not requests per core: the report says plainly that the
  proxy used 0.4 to 0.8 of a core at its plateau and that CPU was not the limit.
- Because the limit is waiting (a process-wide lock for large prompts, one interpreter for short ones), **add replicas
  rather than larger machines**, and judge a replica by its lock wait and in-flight count, not CPU alone
  (`/__cc_metrics`: `cc_proxy_compression_lock_wait_seconds`, `cc_proxy_admission_inflight`,
  [proxy-metrics.md](proxy-metrics.md)).
- Memory request/limit in the shipped manifests (256 MiB / 1 GiB, [../deploy/kubernetes/](../deploy/kubernetes/)) come from
  `docker-compose.prod.yml`, not from a measurement of peak use. The 90-140 MB figures above are idle-warm, and
  bodies of up to 32 MiB are allowed.
- Database load (rows written per request, connection counts) was not measured: the runs used no database.

## Not measured, so no number here

Linux; dedicated hardware; Postgres-backed shared mode; a real provider (TLS, real latency, token cadence, rate limits);
nginx or any balancer in front; bodies above 142 KB; growing conversations (cache and checkpoint hits); the MCP and A2A
gateways; the dashboard under load; the 256-in-flight cap; memory per in-flight request; replica counts above 2.

## Measure your own

The harness is `benchmarks/proxy_load/` (tests: `python -m pytest benchmarks/proxy_load`). It starts a stub provider and N
proxy replicas on free ports and drives them with closed-loop clients. Run it on the hardware you intend to use, with
the database variables unset and `HOME`/`USERPROFILE` pointing at a scratch folder so no real configuration is read:

```
python benchmarks/proxy_load/run_load.py --replicas 1 2 --concurrency 1 4 16 64 --scenarios small,large \
    --streams off,on --repeats 3 --duration 15 --warmup 3 \
    --home <scratch>/home --out-dir <scratch>/logs --results benchmarks/proxy_load/results/<name>.json
```

(The documented run used `--repeats 2 --duration 7 --warmup 1.5`; longer cells and a third repeat tighten the spread.)

- Compare the `direct` column first: it is what the machine and the load generator can do without the proxy. If the
  generator is the limit, give it its own host.
- Read the overhead at concurrency 1 and 4 and the plateau at 64; check that two replicas move towards twice one.
- `proxy_timers` in the JSON (lock wait, lock held, upstream wait, from `/__cc_metrics`) says whether the lock is
  your limit. The proxy's connection switches (`CC_PROXY_KEEPALIVE`, `CC_PROXY_UPSTREAM_POOL`, [proxy-connections.md](proxy-connections.md))
  are recorded in the JSON.
- The harness uses a stub provider and no database. To size Postgres and the real provider path, repeat a smaller test
  through your real stack (nginx or ingress, shared mode) and watch `/__cc_metrics` and the database's own metrics.
- Publish your result next to this page with the machine described, as proxy-capacity.md does.
