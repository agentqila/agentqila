# Proxy capacity: a measured load test, and what it says

Status: first measurements, 2026-12-06, on a shared Windows laptop. **These numbers are pessimistic and noisy; they are
a baseline for judging scaling work, not a sizing guide for production hardware.** The test is scripted and repeatable
(`benchmarks/proxy_load/`), so the same cells can be re-run on a dedicated Linux host and compared.

Update, same day: the proxy now keeps client connections open and reuses its connections to the provider
([proxy-connections.md](proxy-connections.md)). The section "Connection reuse: before and after" below measures that
change on the same machine. The sections before it describe the proxy as it was (one new connection on each side per
request) and are kept as the baseline.

## The machine behind every number below

Intel Core i7-12650H (10 cores, 16 logical CPUs), 31.7 GB RAM, Windows 11 Home 10.0.26200 with the default antivirus
active, running other work at the same time: system CPU was 35-40% busy during almost every cell and 85% in one
2-replica repeat. Proxy: the repository's `.venv` (Python 3.12), `CC_PROXY_NO_DB=1`, local install mode, one process
per replica, the Rust core as built (the build check reports the native extension as stale against the working tree;
numbers are for the extension as built). Load generator and stub provider: separate processes on the same machine
(client Python 3.11). Every cell ran 7 s after a 1.5 s warm-up and was repeated twice (each repeat with freshly started
replicas); the tables show `median (min-max)` of the two repeats. With two repeats the "median" is the mean of both:
read the range, not the middle.

## How to run it

```
# DSN variables unset; HOME/USERPROFILE point at a scratch folder so no real config is read or written.
python benchmarks/proxy_load/run_load.py --replicas 1 2 --concurrency 1 4 16 64 --scenarios small,large \
    --streams off,on --repeats 2 --duration 7 --warmup 1.5 \
    --home <scratch>/home --out-dir <scratch>/logs --results benchmarks/proxy_load/results/<name>.json
```

It starts `stub_upstream.py` (a fake Anthropic Messages / OpenAI chat-completions provider: 50 ms latency, 200-byte
reply; streaming replies arrive as 8 SSE deltas over 100 ms) and N proxy replicas on free ports found at run time
(never 8741 or 8760), the proxies in no-database mode pointed at the stub. Closed-loop clients (4 processes, many
threads) drive a fixed concurrency, spread round-robin over the replicas on the client side (no balancer process, so
no extra hop is measured). Per cell it records requests/s, errors by class, p50/p95/p99, and the CPU and memory of each
proxy process tree (needs `psutil`; without it those columns are skipped, with a note). `--keepalive on,off` switches
client keep-alive; `--extra-cells` adds single cells (the `bulk` scenario is a 120 KB plain-text prompt). The
direct-to-stub baselines are measured first with the same client. Everything it starts is stopped at the end (also on
error) and the ports are checked to be closed; `listeners_remaining_after_stop` in the JSON is the proof. A proxy
needs about 15 s to start the first time; the replicas are warmed with each scenario before measuring.

The proxy's connection switches (`CC_PROXY_KEEPALIVE`, `CC_PROXY_UPSTREAM_POOL` and their limits) are taken from the
environment of the run and recorded in the JSON (`proxy_switches`), so a before/after pair is the same command run
twice. Per cell the JSON also has what the stub saw (`stub_requests`, `stub_connections`: the connections it accepted)
and `proxy_timers`: mean milliseconds per request, read from each replica's `/__cc_metrics`, spent waiting for the
compression lock, holding it, and between sending upstream and the reply headers.

Scenarios: `small` (one short user message), `large` (a conversation of 4 tool results of JSON rows, 142 KB, which
the compression pass reduced to about 99 KB in a direct check: it does run), `bulk` (120 KB plain text, no tool
results), each non-streaming or streaming. Every body carries a unique nonce; 32 distinct bodies per scenario cycle.
Tests: `python -m pytest benchmarks/proxy_load`.

Raw results: `benchmarks/proxy_load/results/run-2026-12-06.json` (+ `.md`, the full table with p99 and CPU per replica);
the second repeat of the 2-replica cells ran separately (`...-rep2-n2.json`, same settings) because a status call at the
end of the first run timed out; `diag-stub-cpu-2026-12-06.json` is a short follow-up that also records the stub's CPU.

## Results

Columns: `direct` is the same client straight to the stub (req/s / p50 ms); then 1 replica and 2 replicas through the
proxy. Concurrency = closed-loop clients. Latencies in ms, client-side, whole response. No request failed in any cell
(0 errors in every cell).

| scenario | conc | direct (req/s / p50) | 1 replica req/s | p50 | p95 | p99 | proxy CPU (cores) | 2 replicas req/s | p50 | p95 |
|---|---|---|---|---|---|---|---|---|---|---|
| small, non-streaming | 1 | 19.4 (19.3-19.6) / 51.8 (51.5-52.0) | 11.8 (10.1-13.4) | 78.6 (69.7-87.5) | 134 (98.5-169) | 213 (133-293) | 0.1 (0.1-0.1) | 9.8 (5.7-13.9) | 118 (68.2-168) | 185 (95.6-274) |
| small, non-streaming | 4 | 77.6 (77.0-78.1) / 51.7 (51.5-51.9) | 35.4 (31.6-39.3) | 99.4 (84.3-115) | 249 (232-267) | 382 (329-436) | 0.3 (0.3-0.4) | 29.9 (16.7-43.1) | 153 (91.0-215) | 311 (125-498) |
| small, non-streaming | 16 | 308 (304-311) / 51.6 (51.5-51.7) | 46.3 (43.4-49.1) | 334 (309-359) | 667 (626-709) | 923 (710-1136) | 0.5 (0.4-0.5) | 43.8 (31.3-56.3) | 377 (266-489) | 748 (590-907) |
| small, non-streaming | 64 | 1189 (1166-1211) / 51.7 (51.7-51.7) | 52.3 (50.7-53.9) | 1412 (1363-1461) | 2199 (2125-2273) | 2358 (2285-2430) | 0.4 (0.4-0.4) | 51.5 (50.7-52.3) | 1542 (1377-1708) | 2371 (2130-2612) |
| small, streaming | 1 | 6.0 (6.0-6.0) / 165 (163-166) | 4.5 (3.9-5.1) | 206 (188-225) | 382 (270-495) | 475 (291-658) | 0.1 (0.0-0.1) | 3.6 (3.4-3.9) | 267 (232-301) | 428 (425-431) |
| small, streaming | 4 | 22.6 (22.4-22.9) / 167 (164-169) | 17.4 (16.4-18.4) | 211 (208-213) | 392 (353-432) | 658 (449-866) | 0.2 (0.2-0.2) | 14.8 (14.7-14.9) | 257 (244-270) | 503 (373-633) |
| small, streaming | 16 | 90.7 (89.1-92.3) / 165 (165-166) | 46.6 (45.7-47.4) | 315 (296-333) | 684 (593-775) | 911 (725-1098) | 0.6 (0.5-0.6) | 44.6 (36.9-52.3) | 361 (266-456) | 669 (634-705) |
| small, streaming | 64 | 364 (356-373) / 168 (166-169) | 56.1 (50.1-62.1) | 1284 (990-1577) | 2456 (2271-2641) | 2588 (2446-2729) | 0.6 (0.5-0.6) | 49.6 (40.4-58.7) | 1629 (1270-1989) | 2328 (2193-2464) |
| large (142 KB tool-heavy), non-streaming | 1 | 18.6 (18.3-18.9) / 53.2 (52.7-53.8) | 7.7 (7.4-8.0) | 114 (94.6-133) | 212 (196-229) | 429 (255-602) | 0.2 (0.2-0.3) | 6.0 (4.6-7.4) | 160 (127-194) | 285 (188-381) |
| large (142 KB tool-heavy), non-streaming | 4 | 73.5 (71.3-75.7) / 53.0 (52.9-53.2) | 18.9 (15.9-22.0) | 187 (150-224) | 415 (306-525) | 992 (646-1338) | 0.6 (0.5-0.6) | 14.8 (12.4-17.1) | 273 (240-306) | 501 (351-651) |
| large (142 KB tool-heavy), non-streaming | 16 | 288 (279-298) / 53.3 (53.2-53.3) | 16.8 (15.1-18.4) | 1012 (944-1080) | 2208 (2106-2310) | 2648 (2522-2775) | 0.5 (0.4-0.6) | 17.1 (10.7-23.4) | 1159 (694-1624) | 2477 (1595-3358) |
| large (142 KB tool-heavy), non-streaming | 64 | 471 (452-490) / 113 (108-118) | 23.8 (22.4-25.1) | 4387 (3737-5037) | 8993 (5560-12427) | 9783 (5865-13702) | 0.5 (0.5-0.6) | 23.3 (18.1-28.4) | 3890 (2807-4973) | 6963 (5282-8644) |
| large, streaming | 1 | 5.6 (5.6-5.7) / 166 (164-167) | 2.4 (1.4-3.4) | 490 (244-736) | 821 (545-1096) | 1101 (992-1209) | 0.1 (0.1-0.1) | 2.9 (2.3-3.4) | 350 (263-437) | 591 (481-702) |
| large, streaming | 4 | 22.6 (20.7-24.6) / 170 (163-177) | 8.3 (3.4-13.1) | 759 (277-1240) | 1349 (582-2117) | 1594 (856-2331) | 0.3 (0.1-0.5) | 11.3 (10.1-12.4) | 344 (278-411) | 670 (579-762) |
| large, streaming | 16 | 89.7 (82.6-96.9) / 171 (165-178) | 12.1 (7.1-17.1) | 2338 (1083-3594) | 2993 (1517-4468) | 3324 (1699-4949) | 0.4 (0.2-0.6) | 19.6 (18.0-21.1) | 890 (768-1012) | 1822 (1679-1965) |
| large, streaming | 64 | 272 (269-275) / 228 (219-236) | 16.2 (11.4-21.0) | 10566 (4411-16721) | 13349 (5829-20870) | 13961 (6872-21051) | 0.3 (0.1-0.5) | 28.6 (27.4-29.7) | 2914 (2807-3022) | 5944 (4301-7587) |

Extra cells (1 replica), including client keep-alive on/off and the plain-text `bulk` prompt; the last column is how
many new TCP connections the client had to open per second (the proxy answers with `Connection: close`, so even with
keep-alive "on" a new connection is opened for every request):

| cell | conc | req/s | p50 | p95 | proxy CPU (cores) | client reconnects/s |
|---|---|---|---|---|---|---|
| small, keep-alive on | 1 | 11.8 (10.1-13.4) | 78.6 (69.7-87.5) | 134 (98.5-169) | 0.1 (0.1-0.1) | 14.9 (14.0-15.9) |
| small, keep-alive off | 1 | 7.3 (3.6-11.0) | 188 (90.0-286) | 268 (122-414) | 0.1 (0.1-0.1) | 9.1 (4.3-13.9) |
| small, keep-alive on | 16 | 46.3 (43.4-49.1) | 334 (309-359) | 667 (626-709) | 0.5 (0.4-0.5) | 66.3 (55.7-76.9) |
| small, keep-alive off | 16 | 40.1 (31.4-48.9) | 437 (332-542) | 813 (669-956) | 0.4 (0.3-0.4) | 50.9 (35.1-66.6) |
| bulk 120 KB plain text | 1 | 6.0 (4.9-7.1) | 166 (125-207) | 279 (214-345) | 0.2 (0.1-0.2) | 8.0 (6.6-9.4) |
| bulk 120 KB plain text | 4 | 12.0 (9.7-14.3) | 330 (229-431) | 754 (665-843) | 0.4 (0.3-0.5) | 15.6 (11.7-19.4) |
| bulk 120 KB plain text | 16 | 13.8 (6.4-21.1) | 1766 (710-2822) | 4067 (1594-6541) | 0.4 (0.2-0.6) | 17.7 (7.4-28.0) |
| large 142 KB tool-heavy | 1 | 7.7 (7.4-8.0) | 114 (94.6-133) | 212 (196-229) | 0.2 (0.2-0.3) | 9.7 (8.9-10.6) |
| large 142 KB tool-heavy | 4 | 18.9 (15.9-22.0) | 187 (150-224) | 415 (306-525) | 0.6 (0.5-0.6) | 25.7 (22.1-29.3) |
| large 142 KB tool-heavy | 16 | 16.8 (15.1-18.4) | 1012 (944-1080) | 2208 (2106-2310) | 0.5 (0.4-0.6) | 20.1 (20.0-20.1) |

## What was measured: the headline numbers

**Proxy overhead (proxy latency minus direct-to-stub latency at the same concurrency), one replica, non-streaming:**

| scenario | conc 1 p50 | conc 1 p95 | conc 4 p50 | conc 4 p95 |
|---|---|---|---|---|
| small | +18 / +36 ms (rep 1 / rep 2) | +46 / +116 ms | +33 / +63 ms | +178 / +213 ms |
| large 142 KB | +79 / +41 ms | +138 / +171 ms | +171 / +97 ms | +467 / +249 ms |

For streaming the added p50 at conc 1 is +60 / +23 ms (small) and +78 / +570 ms (large, rep 1 / rep 2); the
second large-streaming repeat was far worse than the first, which shows how much this machine's other
load moves the result. The overhead is the single number to re-measure on real hardware; here it is tens of
milliseconds for a small prompt and under 100 ms for a 142 KB tool-heavy prompt when the proxy is not queueing.

**Throughput plateau (concurrency 64, req/s per replica):** small non-streaming 52 (51-54), small streaming 56
(50-62), large non-streaming 24 (22-25), large streaming 16 (11-21). Per core actually used by the proxy: about
120 req/s per core for small prompts and about 45 for 142 KB tool-heavy prompts (the proxy used 0.4-0.6 of a core at
its plateau; see below). Roughly 8 ms of proxy CPU per small request and 20-30 ms per large one.

**Two replicas did not add throughput on this machine**: 51 (51-52) req/s small and 23 (18-28) large at concurrency
64, against 52 and 24 for one replica. Latency at moderate load (conc 4-16) was no better either. This is the
opposite of what the scale-out guide assumes and is the most important thing here to understand (next section).

**Keep-alive from the client changes little** because the proxy closes the connection after each response: with
keep-alive "on" the client still reconnected about once per request. "Off" vs "on" at 1 replica, small, conc 16: 40
(31-49) vs 46 (43-49) req/s; at conc 1 p50 188 (90-286) vs 79 (70-87) ms (noisy, but the direction is the same).

**Sizing (this workload shape, this machine):** one replica sustains about 50 req/s of short prompts or about 20-25
req/s of 140 KB tool-heavy prompts before latency climbs steeply (p50 above 1 s from about 16-64 concurrent
requests); a replica used about 90-140 MB RSS. Nothing on this machine suggests the ceiling is CPU: do not convert
these into requests per core for production planning until the dedicated-hardware run exists.

## First bottleneck, with evidence (before connection reuse)

What became of each point is in the next section: point 3 was right for short non-streaming prompts, and point 2 was
wrong for large prompts (the compression lock is their limit; it is now measured directly).

1. **It is not CPU saturation.** At the plateau each replica used 0.4-0.6 of one core (a single saturated Python
   process would show about 1.0), the stub used 0.03-0.07 cores, and the machine was 35-40% busy. The proxy spends
   most of the time waiting.
2. **It is not the per-process compression lock, as far as these data go.** If each replica's lock were the limit,
   two replicas would roughly double the large-prompt plateau; it stayed 24 vs 23 req/s. A 120 KB plain-text prompt with
   no tool results (`bulk`, nothing for the tool-result compressor to do) was as slow as the 142 KB tool-heavy one
   (6.0 vs 7.7 req/s at conc 1, 14 vs 17 at conc 16), so cost follows body size (parsing, scanning and forwarding
   100+ KB in Python) rather than the compression pass alone. Caveat: whether the plain-text prompt is itself
   compressed was not checked, and `lock_wait_ms`, the field that would show lock waiting directly, is only recorded
   to the database sink, which this test does not use. The compression lock therefore stays unproven in both
   directions.
3. **The plateau is shared across replicas, which points to a connection-setup cost in front of or behind the
   proxy.** Each request costs the proxy two fresh TCP connections (the client's, closed after one response because
   the proxy answers HTTP/1.0 style, and a new one to the upstream every time). A side measurement on this machine
   (a throw-away script, not part of the harness): a client opening a fresh connection per request to the stub alone
   managed about 100-145 req/s at 16 threads and +22 ms latency at 1 thread, against 280-310 req/s and no added
   latency with keep-alive. Two connections per request at about 100 connections/s is about 50 req/s, which matches the
   observed small-prompt plateau, and the added latency at conc 1 (+18 to +36 ms) matches two fresh connections. I
   could not separate the Windows loopback / antivirus part of that cost from the Python accept loop, and one
   follow-up attempt with a raw socket client was inconclusive. So: the first bottleneck is most likely connection
   handling (audit finding 5), measured here as "fresh connections are expensive on this machine and the proxy needs
   two per request", and **unconfirmed as the cause until it is re-run on Linux**, where loopback connects are far
   cheaper.
4. Latency under load is queueing: at 1 replica, small prompt, p50 grows from 79 ms (conc 1) to 1.4 s (conc 64) while
   throughput stays at about 50 req/s.

## Connection reuse: before and after

Same machine and settings as above, a few hours later (system CPU 35-37% busy from other work in every cell, other
test runs active on the machine). One replica. "Before" is the current code with `CC_PROXY_KEEPALIVE=0
CC_PROXY_UPSTREAM_POOL=0` (HTTP/1.0, a new client and a new provider connection per request: the old behaviour);
"after" is the default (both on). Four runs, alternating before, after, before, after, so drift in the machine's load
falls on both; each cell 7 s after a 1.5 s warm-up; `median (min-max)` of the two repeats. No request failed in any
cell of any run (0 errors, 0 retries by the pool). The load-test client keeps its connections open in both.

```
CC_PROXY_KEEPALIVE=0 CC_PROXY_UPSTREAM_POOL=0 python benchmarks/proxy_load/run_load.py --replicas 1 \
    --concurrency 1 4 16 64 --scenarios small,large --streams off,on --repeats 1 --duration 7 --warmup 1.5 \
    --home <scratch>/home --out-dir <scratch>/logs --results benchmarks/proxy_load/results/conn-2026-12-06-off-rep1.json
# then the same with both switches 1 (on-rep1), then --rep-offset 1 for off-rep2 and on-rep2
```

| scenario | conc | direct req/s | before req/s | after req/s | change | before p50 | after p50 | before p95 | after p95 | proxy CPU before / after | client connections per s before / after | new upstream connections per 100 requests before / after |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| small, non-streaming | 1 | 19.4 (19.3-19.6) | 12.3 (11.7-12.9) | 15.5 (14.7-16.3) | ×1.26 | 73.2 (72.6-73.8) | 60.5 (60.2-60.8) | 147 (116-177) | 84.5 (73.3-95.7) | 0.11 (0.11-0.11) / 0.12 (0.12-0.12) | 12.5 (12.1-12.9) / 0.0 (0.0-0.0) | 101 (101-101) / 0.7 (0.7-0.7) |
| small, non-streaming | 4 | 77.6 (73.0-77.7) | 45.1 (40.4-49.9) | 52.4 (52.1-52.6) | ×1.16 | 80.5 (77.9-83.2) | 65.8 (65.4-66.3) | 151 (113-189) | 139 (126-151) | 0.39 (0.38-0.40) / 0.40 (0.39-0.40) | 42.9 (40.8-44.9) / 0.0 (0.0-0.0) | 100 (100-100) / 0.8 (0.8-0.8) |
| small, non-streaming | 16 | 308 (300-310) | 71.5 (56.3-86.7) | 113 (107-119) | ×1.58 | 210 (177-243) | 129 (129-130) | 545 (340-750) | 259 (196-322) | 0.67 (0.57-0.77) / 0.84 (0.80-0.88) | 69.0 (60.1-77.9) / 0.0 (0.0-0.0) | 100 (100-100) / 1.2 (1.2-1.3) |
| small, non-streaming | 64 | 1195 (1174-1220) | 66.9 (56.9-77.0) | 110 (103-116) | ×1.64 | 1102 (831-1372) | 570 (547-594) | 2144 (1688-2601) | 1147 (1093-1200) | 0.56 (0.44-0.69) / 0.81 (0.76-0.86) | 61.4 (49.3-73.6) / 0.0 (0.0-0.0) | 100 (100-100) / 3.6 (3.5-3.7) |
| small, streaming | 1 | 6.1 (5.9-6.3) | 4.2 (4.1-4.3) | 5.1 (5.0-5.1) | ×1.20 | 216 (208-224) | 186 (182-189) | 490 (396-584) | 352 (331-373) | 0.07 (0.05-0.08) / 0.06 (0.05-0.07) | 4.3 (4.2-4.4) / 5.1 (5.1-5.1) | 102 (102-102) / 2.1 (2.1-2.1) |
| small, streaming | 4 | 24.2 (23.9-25.1) | 18.7 (18.0-19.4) | 21.4 (21.0-21.7) | ×1.14 | 206 (205-208) | 181 (178-184) | 297 (271-322) | 268 (229-307) | 0.22 (0.20-0.23) / 0.26 (0.23-0.28) | 17.7 (17.5-18.0) / 20.6 (20.4-20.7) | 101 (101-101) / 0.5 (0.5-0.5) |
| small, streaming | 16 | 95.6 (93.7-102) | 38.0 (25.4-50.6) | 44.8 (43.6-46.0) | ×1.18 | 438 (334-542) | 322 (312-333) | 888 (452-1323) | 747 (671-823) | 0.51 (0.38-0.64) / 0.47 (0.46-0.49) | 35.1 (28.9-41.2) / 41.3 (40.7-41.9) | 100 (100-100) / 0.3 (0.3-0.3) |
| small, streaming | 64 | 371 (367-390) | 52.9 (52.6-53.3) | 56.0 (54.6-57.4) | ×1.06 | 1344 (1304-1383) | 1328 (1327-1328) | 2787 (2370-3203) | 2107 (2093-2121) | 0.56 (0.56-0.56) / 0.56 (0.54-0.58) | 50.4 (49.2-51.7) / 51.8 (50.8-52.7) | 100 (100-100) / 0.6 (0.6-0.6) |
| large 142 KB, non-streaming | 1 | 18.6 (18.3-18.9) | 8.0 (7.9-8.1) | 8.6 (8.4-8.7) | ×1.07 | 105 (101-108) | 102 (100-103) | 228 (225-231) | 224 (219-229) | 0.27 (0.27-0.27) / 0.24 (0.24-0.24) | 7.8 (7.7-7.9) / 0.0 (0.0-0.0) | 101 (101-101) / 1.3 (1.3-1.3) |
| large 142 KB, non-streaming | 4 | 74.9 (74.4-75.6) | 23.7 (20.4-27.0) | 23.9 (22.3-25.6) | ×1.01 | 146 (140-151) | 149 (125-173) | 297 (225-370) | 334 (297-372) | 0.72 (0.60-0.84) / 0.69 (0.67-0.70) | 22.8 (21.8-23.9) / 0.0 (0.0-0.0) | 100 (100-100) / 0.5 (0.4-0.5) |
| large 142 KB, non-streaming | 16 | 290 (286-302) | 23.1 (22.4-23.9) | 23.6 (21.7-25.6) | ×1.02 | 673 (660-686) | 700 (583-817) | 1302 (1189-1415) | 2079 (1494-2665) | 0.77 (0.75-0.78) / 0.70 (0.67-0.73) | 20.0 (19.3-20.7) / 0.0 (0.0-0.0) | 101 (101-101) / 0.5 (0.4-0.6) |
| large 142 KB, non-streaming | 64 | 494 (467-529) | 33.5 (33.3-33.7) | 30.7 (30.0-31.4) | ×0.92 | 2497 (2488-2506) | 2708 (2695-2720) | 4214 (4121-4307) | 4439 (4364-4515) | 0.76 (0.73-0.78) / 0.63 (0.60-0.66) | 27.0 (26.4-27.6) / 0.0 (0.0-0.0) | 100 (100-100) / 14.7 (14.3-15.1) |
| large 142 KB, streaming | 1 | 5.7 (5.4-6.1) | 4.3 (4.3-4.3) | 4.5 (4.4-4.6) | ×1.05 | 221 (217-225) | 204 (198-209) | 434 (423-445) | 383 (360-406) | 0.14 (0.14-0.14) / 0.15 (0.13-0.17) | 4.3 (4.2-4.3) / 4.4 (4.4-4.4) | 102 (102-102) / 2.4 (2.4-2.4) |
| large 142 KB, streaming | 4 | 23.7 (21.4-24.4) | 16.4 (15.4-17.3) | 17.3 (16.9-17.7) | ×1.06 | 227 (224-230) | 214 (210-218) | 369 (308-431) | 371 (361-382) | 0.50 (0.48-0.52) / 0.53 (0.51-0.55) | 15.9 (15.4-16.5) / 17.2 (16.7-17.6) | 101 (101-101) / 0.6 (0.6-0.6) |
| large 142 KB, streaming | 16 | 95.5 (83.9-99.3) | 20.5 (18.3-22.7) | 23.4 (22.3-24.6) | ×1.14 | 741 (690-792) | 681 (603-758) | 1700 (1222-2178) | 1347 (1147-1546) | 0.67 (0.62-0.71) / 0.71 (0.68-0.73) | 17.8 (16.1-19.6) / 21.7 (20.8-22.6) | 101 (101-101) / 0.5 (0.5-0.5) |
| large 142 KB, streaming | 64 | 298 (290-308) | 26.2 (25.9-26.6) | 25.6 (23.9-27.3) | ×0.98 | 3466 (3406-3526) | 3544 (3402-3685) | 4977 (4607-5347) | 4855 (4192-5518) | 0.59 (0.54-0.65) / 0.67 (0.67-0.67) | 20.1 (19.4-20.8) / 20.0 (18.5-21.5) | 101 (101-101) / 18.2 (18.1-18.2) |

Raw results: `benchmarks/proxy_load/results/conn-2026-12-06-{off,on}-rep{1,2}.json` (+ `.md`).

### What moved

- **Short non-streaming prompts: the plateau rose by about half.** Concurrency 64: 67 (57-77) to 110 (103-116) req/s;
  concurrency 16: 72 (56-87) to 113 (107-119). Two more repeats of each side in the diagnostic runs below gave 64 and
  79 before, and 92, 106, 108 and 110 after at concurrency 64 (the last two with a larger pool), so the four
  "before" samples are 57-79 and the six "after" samples 92-116: the gain at 64 is outside the spread. At concurrency 16 the "before" side is too noisy to give a ratio: its four samples were 56, 82, 87 and
  94 req/s against 87, 94, 107 and 119 after.
- **Latency of an unloaded short request fell by about 13 ms.** Concurrency 1: p50 73 to 60.5 ms and p95 147 to 85
  ms; the stub alone takes 51.5 ms, so the proxy's added p50 went from about 22 ms to about 9 ms. Under load the p50
  roughly halved (concurrency 64: 1.1 s to 0.57 s) because the queue is served faster.
- **The connections are really reused.** The client opened no new connection after the first (0.0 per second,
  against one per request before), and the stub accepted about 1 new connection per 100 requests instead of 100 (15
  to 18 per 100 in the large-prompt cells at concurrency 64, where the pool's 32 idle connections are fewer than the
  64 in flight and each cell is only about 300 requests long). The proxy's own timer from "request sent upstream" to
  "reply headers" fell from 62-67 ms to 53-55 ms on one replica (the stub takes 50 ms): about 10 ms of every upstream call was the
  new connection.

### What did not move

- **Large (142 KB) prompts: nothing.** Every cell is inside the spread; over all repeats at concurrency 64 the
  "before" samples were 27, 30, 33 and 34 req/s and the "after" samples 28, 30, 31, 31, 32 and 34. (The table's ×0.92
  at concurrency 64 is not evidence of a regression: its two "before" repeats happened to be the two highest of the
  four, and the ten samples overlap.) Their limit was never the connections; see the next bottleneck.
- **Streaming: a little at low concurrency, not the plateau.** p50 fell by 25-30 ms at concurrency 1 and 4 (216 to 186
  ms, 206 to 181 ms), throughput there rose 14-20%, and the plateau at concurrency 64 is unchanged within noise (53
  to 56 req/s in the table; the diagnostic repeats gave 60 and 89, which shows how wide the scatter is for this cell).
  A streamed answer still ends with `Connection: close` (its end is the end of the connection), so the client opens a
  new connection for every stream as before (the table's "client connections per s" column); only the provider side
  is reused. This matters less than the table suggests for real use: the stub's stream lasts 0.15 s, a model's lasts
  seconds, and one connection per stream is small against that.
- **CPU per request.** The proxy used more of a core (0.56 to 0.81 at concurrency 64, short prompts) because it
  served more requests: about 7.5 ms of proxy CPU per short request (about 8.5 ms before). The work per request is
  much the same; what went away was waiting.

### The next bottleneck, with evidence

Diagnostic runs, both switches on unless stated, two repeats, timers from the proxies' own `/__cc_metrics`
(`conn-diag-2026-12-06-{on,off,on-pool128}.json`). "Lock wait" is the mean time one request waited for the
process-wide compression lock (the one lock every request's transform runs under); "held" is the mean time it then
held it.

| cell | replicas | req/s | p50 ms | proxy CPU (cores, all replicas) | lock wait ms | lock held ms |
|---|---|---|---|---|---|---|
| large, non-streaming, conc 16 | 1 | 21.9 (21.3-22.6) | 762 (760-764) | 0.67 (0.61-0.73) | 110 (102-119) | 41.6 (39.5-43.7) |
| large, non-streaming, conc 64 | 1 | 32.5 (30.6-34.4) | 2924 (2648-3200) | 0.70 (0.67-0.73) | 458 (388-527) | 36.3 (31.3-41.4) |
| large, non-streaming, conc 64, both switches off | 1 | 28.6 (27.0-30.3) | 3033 (2684-3382) | 0.61 (0.59-0.63) | 566 (527-606) | 39.1 (34.8-43.4) |
| large, non-streaming, conc 64 | 2 | 43.9 (40.7-47.0) | 1874 (1633-2114) | 1.05 (0.95-1.15) | 348 (328-368) | 47.3 (40.3-54.2) |
| small, non-streaming, conc 64, both switches off | 1 | 71.4 (64.3-78.6) | 887 (774-1000) | 0.61 (0.52-0.71) | 2.4 (0.2-4.6) | 5.0 (4.8-5.2) |
| small, non-streaming, conc 64 | 1 | 98.6 (91.6-106) | 665 (605-726) | 0.70 (0.63-0.77) | 96.5 (95.3-97.6) | 4.4 (4.1-4.8) |
| small, non-streaming, conc 64 | 2 | 141 (117-166) | 437 (351-524) | 1.05 (0.87-1.23) | 56.9 (49.2-64.5) | 6.3 (5.5-7.0) |
| small, non-streaming, conc 64, pool of 128 per host | 1 | 109 (108-110) | 587 (539-635) | 0.78 (0.77-0.79) | 89.8 (85.6-93.9) | 4.1 (3.8-4.5) |

1. **Large prompts are limited by the compression lock, and were before this change.** Each large request holds the
   lock for about 40 ms, so one process can pass at most about 1000 / 40 = 25 of them per second through it; the
   plateau is 22-34 req/s. At concurrency 64 a request waits about half a second for the lock (458 ms with reuse, 566
   ms without) out of a p50 of about 3 s. The first report left the lock "unproven in both directions" because the
   timer was not read; it is the limit for this workload. Removing connection setup could not help, and did not.
   The safe way to narrow the lock (per-request state out of the shared interceptor first) is a change to the core
   and the interceptor, not to the proxy's connection handling.
2. **Short prompts now queue inside the process instead of on connections.** With reuse on, a short request at
   concurrency 64 waits 97 ms for the same lock (2.4 ms without reuse, when the requests arrived more slowly), the
   process uses 0.7-0.8 of a core, and a bigger pool changes nothing (109 against 99-110 req/s). One Python process
   doing about 7.5 ms of work per request under one interpreter lock cannot pass about 130 req/s; the plateau is
   92-116.
3. **A second replica now adds throughput, which it did not before**: short prompts 141 (117-166) req/s against 99
   (92-106) for one replica at concurrency 64, large prompts 44 (41-47) against 32.5 (31-34). Before the change two
   replicas gave 51 against 52 and 23 against 24. It is about ×1.4, not ×2: each of the two replicas used only about half
   a core, so something outside the proxy processes still limits this machine at that rate (the load generator, the
   stub and the proxies share 16 logical CPUs with other work). That part is not identified; it needs the dedicated
   host.

Sizing, revised for this machine and workload: about 100 req/s of short non-streaming prompts per replica (was about
50-70), still about 25-30 req/s of 140 KB tool-heavy prompts per replica, and replicas now help.

## What was NOT measured

- Real providers: real TLS, real latency, real token streaming cadence, provider rate limits. The stub replies in 50
  ms and has a tiny reply body, which minimises upstream cost and makes the proxy's own share large.
- Postgres-backed shared mode, multi-replica shared state (rate-limit windows, checkpoint read-through, budget
  ledger), recording to the database, and `proxy_overhead_ms` from the proxy's own records (the lock timers are now
  read from `/__cc_metrics`, see above).
- Connection reuse against a real provider: TLS reuse is tested (one handshake for several calls, verification
  unchanged) but its saving was not measured here (the stub is plain HTTP on loopback; a TLS handshake to a remote
  host costs far more than the 10 ms seen here, so the real gain per call should be larger). Reuse behind nginx (the
  shipped template opens a connection per request to the proxy), the client keep-alive and the pool measured
  separately (only both off and both on were run), and how often a provider closes an idle connection at the moment
  of reuse (the one case where a POST gets a 502 it would not have got: see proxy-connections.md).
- Linux, dedicated hardware, a real load balancer in front, nginx keep-alive, TLS termination.
- The dashboard under load, request bodies above 142 KB, conversations that grow turn by turn (the cache and
  checkpoint paths see repeated prefixes in real use; here every body is unrelated to the last, and the compile cache
  hit counts in the JSON show repeats of the 32-body cycle do hit it), the MCP and A2A gateways, OpenAI chat-completions
  through the proxy (the stub speaks it, the runs used the Anthropic path), and the 256-in-flight admission cap
  (concurrency 64 never reached it).
- Memory per in-flight request beyond the RSS figures in the JSON (about 90 MB idle-warm, 140 MB after large
  prompts).
- A third repeat: with two repeats the spread is only indicative, and the machine load varied between them
  (a repeat of the same cell differing by 2x is common here).

## Re-running to judge scaling work

Use the same command on the target host and compare the `direct` columns first (they show what the machine and client
can do without the proxy), then the overhead at concurrency 1 and 4 and the plateau at 64. A change that removes a
real bottleneck should raise the plateau and move the 2-replica column towards twice the 1-replica column; if the
2-replica column stays flat as it does here, the limit is outside the proxy process.
