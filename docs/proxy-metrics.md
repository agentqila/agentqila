# Proxy metrics and logs

## GET /__cc_metrics

Prometheus text format (`text/plain; version=0.0.4`), served by the proxy process itself. Numbers and fixed labels
only: no prompt, reply, user, agent, model, path or error text ever appears, and every label value comes from a short
fixed list (anything else is counted as `other`).

Access follows `/__cc_status`: a loopback caller (peer and Host) is served. A scraper on another machine sends
`Authorization: Bearer <token>` where the token is `CC_PROXY_METRICS_TOKEN` (at least 16 characters; shorter is
ignored with a warning). Without a token a remote caller gets 403 `metrics_loopback_only`; with one, a missing or wrong
bearer gets 401 `metrics_unauthorized`. The Host / Origin guard (docs/proxy-origin-guard.md) applies first.

| Series | Type | Labels |
|---|---|---|
| `cc_proxy_requests_total` | counter | `family` (anthropic, openai, gemini, mcp, a2a, internal, other), `outcome` (2xx 3xx 4xx 5xx no_response) |
| `cc_proxy_upstream_latency_seconds` | histogram | `family`; seconds to the upstream's response headers |
| `cc_proxy_upstream_errors_total` | counter | `family`; connect or header failures |
| `cc_proxy_compression_duration_seconds` | histogram | time inside the process-wide compression lock |
| `cc_proxy_compression_lock_wait_seconds` | histogram | wait for that lock |
| `cc_proxy_compression_bytes_before_total` / `_after_total` | counter | request bytes in and forwarded |
| `cc_proxy_compression_tokens_saved_total` | counter | estimate, 4 bytes per token |
| `cc_proxy_fail_open_total`, `cc_proxy_fail_closed_total` | counter | `component` (compression, moderation, secret_guard, stream_guard, other) |
| `cc_proxy_inflight_requests`, `cc_proxy_open_streams` | gauge | |
| `cc_proxy_admission_inflight`, `_limit`, `_rejected_total` | gauge / counter | `proxy_busy` refusals |
| `cc_proxy_telemetry_queue_depth`, `cc_proxy_telemetry_dropped_total` | gauge / counter | trace writer queue |
| `cc_proxy_origin_refused_total` | counter | `code` |
| `cc_proxy_streams_ended_on_shutdown_total` | counter | streams told the proxy was stopping |
| `cc_proxy_start_time_seconds` | gauge | |

Counters are per process and reset on restart. Not covered: stream guard failures that are only logged, and
per-model or per-workspace breakdowns (deliberately: unbounded labels).

## Logs

| Variable | Values | Default |
|---|---|---|
| `CC_LOG_LEVEL` | DEBUG, INFO, WARNING, ERROR, CRITICAL | INFO |
| `CC_LOG_FORMAT` | `text`, `json` | text |

JSON: one object per line with `ts` (UTC, milliseconds), `level`, `logger`, `message`, `request_id` when the line was
written while serving a proxied request, and `exc` for a traceback. An invalid value keeps the default and logs a
warning. Log lines carry the same content as the text format: fixed codes and type names, never request content.
