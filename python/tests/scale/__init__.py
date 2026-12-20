"""The C3 R3 scaling test (Task 13): k proxy replicas behind a per-request round-robin balancer, over one Postgres
reached through a fault relay, against a fake Anthropic-shaped provider, driven by a seeded load generator.

- `rr_balancer`  asyncio HTTP/1.1 reverse proxy, round-robin per request, `x-scale-replica` on every response,
                 `x-scale-pin` (test only) to send one request to a chosen upstream.
- `fault_relay`  the TCP relay between the replicas and Postgres (`cut()` / `restore()`), over `_tcp_relay`.
- `fake_provider` the provider: fixed usage, 50 ms, streaming and not, each received body recorded by `x-scale-req`.
- `loadgen`      the seeded corpus (40 lanes of 8-30-turn conversations) and the asyncio client / open-loop driver.
- `replicas`     k `proxy/cc_proxy.py` processes (and dashboards) with their own ids and ports, one DSN and key set.
- `world`        the seeded scratch database: 6 workspaces in 2 organizations, users, tokens, tools, a gateway.
- `scenarios`    G1-G10, each returning gates with the value, the threshold and how it was measured.
- `report`       the gates, per replica counts, the printed table and the JSON (`scale-report.json`).

`demo/c3/scaling.py` runs it all; `report_example.json` is the JSON's schema example (never a run's output)."""
