# Proxy configuration: request and upstream limits

These variables are read once, when the proxy starts. An invalid value or `0` logs a warning and the default is
used. `/__cc_status` shows the values in effect in its `timeouts` section. They come from the proxy-hardening plan,
decision D4.

| Variable | Default | What it limits | When it is exceeded |
|---|---|---|---|
| `CC_PROXY_MAX_BODY` | 33554432 (32 MiB) | Request body size. A route with its own smaller cap (MCP, A2A) keeps that cap. | 413 `body_too_large` |
| `CC_PROXY_BODY_READ_TIMEOUT` | 30 s | Time to receive the whole request body. `inf` or `off` disables it. | 408 `body_timeout` |
| `CC_PROXY_MAX_INFLIGHT` | 256 | Proxied POST requests in flight on this replica. Status routes are not counted. | 503 `proxy_busy` with `Retry-After: 1` |
| `CC_UPSTREAM_CONNECT_TIMEOUT` | 10 s | Connecting to the provider | 502 `upstream_unreachable` |
| `CC_UPSTREAM_HEADER_TIMEOUT` | 600 s | Time until the provider sends its response headers. A non-streamed call with extended thinking or a large `max_tokens` sends its headers only after it has finished generating. | 504 `upstream_header_timeout` |
| `CC_UPSTREAM_IDLE_TIMEOUT` | 300 s | Time without any byte from the provider during a reply. Anthropic sends a ping about every 15 s. | The stream is closed and recorded as incomplete. A non-streamed reply gets 504. |
| `CC_UPSTREAM_DEADLINE` | 3600 s | The whole upstream call. `inf` disables it, and `/__cc_status` then shows `deadline_disabled_warning`. | 504 `upstream_deadline` |

The upstream timeouts accept `inf` or `off` to disable one phase. The overall deadline still applies to every
phase unless it is disabled too.

**Sizing `CC_PROXY_MAX_INFLIGHT`:** use peak concurrent sessions x (1 + subagent fan-out) x 2. The proxy logs a
one-time warning when the in-flight count passes 80 % of the limit.

Error bodies follow D9: `{"error":{"type":"proxy_error","code":...,"message":...,"request_id":...}}`, and the
same id is sent in the `x-cc-request-id` header.

## Recording outbox (hardening Task 11)

| Variable | Default | Meaning |
|---|---|---|
| `CC_OUTBOX` | on | `0` turns the outbox off. Usage rows the database cannot take are then counted as insert failures, as before. |
| `CC_OUTBOX_DIR` | `~/.context-compiler/outbox/<replica id>` | Where this process keeps the usage rows it could not write. One process per directory: an exclusive `outbox.lock` is taken. A second process on the same directory runs without an outbox, and `/__cc_status.recording.outbox_locked_by_other` is `true`. |

**One-off migration: the `idem_key` unique index.** `schema.sql` adds the column `cc_llm_usage.idem_key`. The proxy
then creates its unique index at start, best effort, with `CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS
ux_cc_llm_usage_idem_key ON cc_llm_usage (idem_key) WHERE idem_key IS NOT NULL` on an autocommit connection, so the
table is never locked. Until that index exists, the proxy neither sets `idem_key` nor deduplicates replays. Without
the index, a crash between a replayed row's commit and its acknowledgement can write that row twice. To create the
index by hand (for example when the proxy's role cannot create indexes), run that statement once.

**What the outbox keeps on disk.** For usage rows, the outbox keeps the columns the proxy writes to `cc_llm_usage`
(ids, model, token counts, timings, completion words): numbers and labels, never prompt or reply text. For decision
rows it keeps a content-minimal copy:
- `cc_guard_events`: ids, kind, action and cost, with the message passed through the secret scrubber and clipped to
  200 characters.
- `cc_guardrail_events`: the rule name, action and source, with its `detail` dropped.
- `cc_breakpoint_events`: ids and mode, with the trigger detail reduced to its numeric and boolean values.

The replayed database row carries the same minimal values. On POSIX the directory is `0700` and the file `0600`. On
Windows the outbox relies on the user profile's ACL (`~/.context-compiler`), so keep `CC_OUTBOX_DIR` inside the
proxy user's profile or a directory with the same protection.

**Lock caveat.** The one-process-per-directory lock is an OS file lock (`flock` on POSIX, `msvcrt.locking` on
Windows). It is not reliable on network filesystems (NFS, SMB), so keep `CC_OUTBOX_DIR` on local disk.

**The idem_key index state** is in `/__cc_status.recording.idem_index`:

| State | Meaning |
|---|---|
| `valid` | The index exists and replays are deduplicated. |
| `valid_dedup_off` | The index is valid, but the proxy has not turned the dedup on yet (an earlier lookup failed). It checks again on the next successful replay ping, at most once a minute. |
| `building` | The background build is still running. Waiting for a lock is bounded at 5 s; the build itself has no statement timeout, because a large table can take a long time and a timed-out concurrent build would leave an invalid index. |
| `building_elsewhere` | Another replica is building the index right now. This replica leaves it alone and checks again at its next start. |
| `invalid` | A failed concurrent build left an unusable index. The proxy drops it and builds it again. |
| `owner_denied` | The proxy's role may not create the index. Run the migration above as the table owner. |
| `error` | The build failed for another reason (see the proxy log). |

**Replayed decision rows are content-minimised.** A decision row written after an outage is the minimal copy kept on
disk, not the full row:
- the guard message is clipped to 200 characters;
- the guardrail `detail` is NULL;
- a breakpoint's `trigger_detail` holds only its numeric and boolean values, so the condition name is lost.

These rows carry no marker column, so they cannot be told apart from rows written without an outage. The proxy's own
log shows the outage window.

**Schema apply at start.** Each `ALTER TABLE ... ADD COLUMN` in `schema.sql` needs a brief ACCESS EXCLUSIVE lock. The
proxy applies the schema under `lock_timeout` 5 s and retries 3 times. If a long query on the table still holds the
lock, the proxy starts anyway on the columns the database already has, and `/__cc_status.recording.schema` reads
`lock_timeout`.
