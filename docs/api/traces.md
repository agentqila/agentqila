# Traces API

The endpoints behind the dashboard's Traces page: the list of spans, and the calls and messages of one span. Any client can
call them; the dashboard is one client. A test (`python/tests/test_traces_load.py`) fails when a route or a paging field is
missing from this page.

Send the dashboard token as `Authorization: Bearer <token>` (or the dashboard session cookie). Base URL: the dashboard, port
8741 by default. Responses are gzip-compressed when the client accepts it.

| Method and path | Who | What |
|---|---|---|
| `GET /api/spans` | read | The newest spans with their call counts and token totals |
| `GET /api/spans/{span_id}/calls` | read | The telemetry packets of a span (call waterfall) |
| `GET /api/spans/{span_id}/messages` | content | The same calls with short previews of the original and compressed text |

## GET /api/spans

`limit` (default 50, at most 200), `run`, `runs`, `session`, `with_calls`: unchanged. A plain JSON list, newest first. Each
span carries `call_count` (not `total_calls`), `start_time`, `end_time`, token totals, `tokens_saved`, `avg_quality` and a
`lineage` object. The page asks for `limit=20`.

## GET /api/spans/{span_id}/calls and /messages

A span's calls are the packets recorded with its id plus, for a proxy run, the run's packets that carry the run id but no span
id and fall inside the span's own time window.

| Parameter | Meaning |
|---|---|
| `limit` | `/calls`: absent or `0` returns every call (the original contract; a long span can hold tens of thousands). `1`-`5000` returns the **newest** N calls, oldest first. `/messages`: default 500, at most 2000. The Traces page uses 200 for `/calls` and 100 for `/messages`. |
| `before` | The cursor of an older page: the value of the `X-Next-Before` header of the previous answer, `<iso timestamp>|<packet id>`. URL-encode it. A malformed cursor is `400 {"error": "malformed before cursor"}`. |

The body stays a plain JSON list in both modes. With `limit` (always on `/messages`) the answer carries two headers:

| Header | Meaning |
|---|---|
| `X-Has-More` | `1` when older calls remain, else `0` |
| `X-Next-Before` | Only when `X-Has-More` is `1`: pass it as `before` to read the next older page |

Walk a long span newest to oldest: read `?limit=200`, then repeat with `&before=<X-Next-Before>` until `X-Has-More` is `0`.
Pages never overlap and never skip a call. The server reads `limit + 1` rows to know whether more remain; it never counts.

Each call: `seq` (position within the page), `packet_id`, `source_type`, `source_name`, `input_tokens`, `output_tokens`,
`compression_ratio`, `quality_score`, `latency_ms`, `pii_count`, `blocked`, `timestamp`, `completeness`,
`redundancy_removed`, `structure_preserved`. `/messages` adds `original_preview` and `compressed_preview` (500 characters at
most) when stored content is allowed to be read.
