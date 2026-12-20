# Stopping the proxy: streams, in-flight wait, listen backlog

## What happens to a stream that is still open

A model stream can run for up to an hour. When the proxy stops (SIGTERM, SIGINT, `/__cc_shutdown`), each relayed SSE
stream still open is ended with one error event in the client's own format, never a silent cut, and nothing is written
after it:

| Route family | Event |
|---|---|
| Anthropic | `event: error` / `{"type":"error","error":{"type":"api_error","message":"AgentQila: the proxy is shutting down (proxy_shutting_down); retry the request."}}` |
| OpenAI chat | `data: {"error":{"message":...,"type":"server_error","code":"proxy_shutting_down"}}` |
| OpenAI Responses | `event: error` / `{"type":"error","code":"proxy_shutting_down",...}` |
| Gemini | `data: {"error":{"code":503,"status":"UNAVAILABLE",...}}` |

Events are whole: the relay only writes complete SSE events, and the shutdown takes the stream's lock first. A client
that is not reading (its relay is blocked in a write) is skipped after 0.5 s. Counted in
`cc_proxy_streams_ended_on_shutdown_total` (docs/proxy-metrics.md).

## Shared mode: how long it waits

1. SIGTERM: not ready (`/__cc_ready` 503), keeps serving `CC_DRAIN_S` seconds (default 10, at most 300).
2. The listener closes; the proxy waits for in-flight requests up to `CC_DRAIN_INFLIGHT_S` (default 30, 0-3600).
3. Streams still open are ended with the event above, then the final flushes run.

Set the orchestrator's termination grace period to `CC_DRAIN_S` + `CC_DRAIN_INFLIGHT_S` + about 15 s, or the process is
killed before step 3. To let long streams finish on their own, raise `CC_DRAIN_INFLIGHT_S` (up to 3600) and the grace
period with it. Local mode stops at once and tells open streams immediately (no wait).

## Listen backlog

`CC_PROXY_LISTEN_BACKLOG` (default 128, 1-4096) is the queue of connections waiting to be accepted. It was the
library's 5, which a burst of agents overflows (the client sees a refused or slow connect). The OS may cap it lower.

## Keep-alive

The proxy answers HTTP/1.1 and keeps client connections open between requests, with an idle timeout
(`CC_PROXY_KEEPALIVE_IDLE_S`, 30 s) and a cap on requests per connection; connections to the provider are reused from
a bounded pool. See [proxy-connections.md](proxy-connections.md) (`CC_PROXY_KEEPALIVE=0` and
`CC_PROXY_UPSTREAM_POOL=0` restore one connection per request on either side).

When a replica starts draining (`CC_DRAIN_S`) or stops, connections idle between requests are closed at once and
every answer from then on carries `Connection: close`, so a balancer's kept-alive connections move to another
replica; idle provider connections are closed after the in-flight wait.
