# Proxy troubleshooting

Four questions, answered from what the proxy does today. The proxy's own status is at `GET /__cc_status` on the proxy's
port (loopback only); most checks below read one field of it.

## Nothing shows up in the dashboard

Work from the client towards the database.

1. **Is the client talking to the proxy?** `recent_clients` in `/__cc_status` lists the clients the proxy has seen
   (content-free, newest last). If your agent is not there, it is not reaching the proxy: check its base URL
   (`ANTHROPIC_BASE_URL`, or the Codex equivalent) and that the proxy is the process listening on that port.
2. **Was the call refused before it was recorded?** `attribution.outcomes` counts refusals by code (`invalid_credential`,
   `credential_required`, `attribution_unavailable`, ...). A refused call never reaches the provider. In shared mode every
   request needs a workspace token (`ccwt_...`); local mode forwards without one.
3. **Does the proxy have a database?** The proxy reads its Postgres DSN from `CC_PROXY_DSN`, else `metrics_dsn` in
   `cc.config.json`; `CC_PROXY_NO_DB=1` turns it off. Without one it still proxies, but nothing is stored. At start the
   log says `PostgreSQL connected` or `PostgreSQL failed: <error type>`.
4. **Are rows failing to write?** `usage_insert_failures` and `usage_insert_last` in `/__cc_status` count usage rows the
   database refused (the last one's error type only). `recording` shows the outbox: rows the database could not take
   are kept on disk and replayed (`CC_OUTBOX`, `CC_OUTBOX_DIR`; `outbox_locked_by_other: true` means a second process
   holds the directory, see [configuration.md](configuration.md)).
5. **Is the dashboard reading the same database?** The dashboard and the proxy must use the same `metrics_dsn`.
6. **Is trace recording on?** `CC_PROXY_TRACE=0` turns the execution trace off. Tool decisions are on unless
   `CC_PROXY_TOOL_DECISIONS=0` (`tool_decisions` in `/__cc_status`).

Request and reply text is not stored unless `CC_PROXY_STORE_CONTENT=1` (and the client profile and protection settings
allow it), so an empty content view is normal on a default install.

## A call was blocked

A refusal the proxy writes itself has one body, in the client's own error shape:

```
{"type": "error", "error": {"type": "...", "code": "...", "message": "...", "request_id": "..."}}
```

(the Anthropic shape keeps its top-level `type: "error"`; the OpenAI shape is `{"error": {...}}`; the Gemini shape keeps
its own fields and adds `request_id`). Read it in this order:

- **`code`** is the stable machine name (the table below). Scripts and clients should match on it.
- **`type`** follows the status: `authentication_error` only for 401, `permission_error` for 403, `rate_limit_error` for
  429, `invalid_request_error` for other 4xx, `api_error` (`overloaded_error` while a replica is busy or starting) for
  5xx; the OpenAI shape says `server_error` for 5xx.
- **`message`** is one sentence: what happened and what to do. A budget, rule or moderation block carries its own
  sentence from the engine that decided it (it names the rule and where to change it: the dashboard's Safety page).
- **`request_id`** is the same value as the `X-Request-Id` response header. Give it when you ask for help; for an
  upstream failure the proxy log has a line `proxy_error <request_id> <kind> <error>` with the detail that is never
  sent to the client. Errors in the upstream shape also carry `x-cc-request-id` (same value).

A 400 or 403 also carries `x-should-retry: false` so the Anthropic SDKs do not retry it. A 429 and the 503s that say
"retry in a moment" set `Retry-After`. Fix the cause and send the request again.

Blocks written by the guard (runaway guard, content moderation, debug mode) are HTTP 400 `invalid_request_error` with
code `runaway_guard` or `content_moderation`. The cache-miss guard answers HTTP 409 `cache_miss_cost` with the cause and
the estimated cost; resend with the header `X-CC-Confirm-Cache-Miss: 1` to go ahead.

## Compression is off for one agent

The level a request runs at is the lower of the proxy's own level (lowered further under context pressure) and its
client profile's `level` (`O0` to `O3`). A profile can cap compression, never raise it ([client-profiles.md](client-profiles.md)).

- The built-in `codex` profile is `O0` (no compression); `claude_code` is `O2`; `embedded_sdk` is `O0`. A client your
  `CC_CLIENTS_FILE` (or the managed `~/.context-compiler/clients.json`) maps to a profile with a low `level` is capped
  the same way. Check with `aq profile show --client <id>`.
- The profile is picked by route and `User-Agent` (`match.routes`, `match.user_agent`). An agent whose User-Agent matches
  no profile gets `default_client`. `/__cc_status.clients` reports the client profiles in force; a file that fails
  validation is refused as a whole and the previous table stays (`aq profile check <file>` prints the issue codes).
- A request is not transformed when it is too small to gain (the gain gate: `CC_GAIN_GATE_PCT`, `CC_GAIN_GATE_TOKENS`;
  values the core applied are in `/__cc_status.compression_config`). The request's trace shows each step as `skipped`
  with the reason.

## The proxy does not use the key pasted in the console

A provider key pasted on Connect your first agent is stored sealed in the database; each proxy decides whether to use it
with `CC_PROXY_STORED_KEYS`, set in **that proxy's** environment (not the dashboard's):

- `auto` (the default): the pasted key only fills a gap. A proxy that already has its own key for that provider
  (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `cc.config.json` `provider_keys`) keeps using its own key.
- `on`: the proxy prefers the pasted key over its own key (a routed provider row's own credential still wins).
- `off`: the proxy never reads pasted keys (no database lookup for keys at all).

The value is read once at start: restart the proxy after changing it. An invalid value is logged once and read as `auto`.
To read stored keys a proxy also needs the dashboard's database (`CC_PROXY_DSN`) and the same `CC_ENCRYPTION_KEY`.
The Connect page shows, per proxy, its mode, whether it can open the saved key and which key it uses.

**Changed in this release:** the first release of pasted keys let a stored key beat the proxy's environment key on every
proxy. The default is now `auto` (the proxy's own key wins); set `CC_PROXY_STORED_KEYS=on` to keep the old behaviour.

Each proxy publishes this state in its row of `cc_dataplane_replica_state` (column `stored_keys`, words and booleans only,
never a key). Start-up adds the column; with `CC_SCHEMA_AUTO_MIGRATE=0` run the usual `agentqila db migrate --apply`
after upgrading, or the page lists only the proxy the dashboard reads directly (the proxies keep working either way).

## Which status and code means what

| Status | Codes | Meaning and what to do |
|---|---|---|
| 400 | `invalid_body`, `invalid_conversation`, `invalid_tools`, `unsupported_provider`, `unsupported_transport`, `responses_path_unsupported`, `responses_resume_unsupported`, `budget_exhausted`, `department_budget_exceeded`, `content_moderation`, `runaway_guard` | The request is not accepted as sent. Read the message; change the request, the setting or the budget named. |
| 401 | `credential_required`, `invalid_credential`, `client_provider_key`, `gateway_identity_required`, `token_revoked`, `token_expired`, `metrics_unauthorized` | No usable AgentQila credential. Send a current workspace token. |
| 403 | `host_not_allowed`, `origin_not_allowed`, `workspace_not_permitted`, `project_not_permitted`, `run_in_another_workspace`, `forwarded_identity_not_permitted`, `tool_not_permitted`, `tool_filtering_unsupported_path`, `client_tools_denied`, `metrics_loopback_only` | Authenticated but not allowed. `host_not_allowed` / `origin_not_allowed`: see [proxy-origin-guard.md](proxy-origin-guard.md). |
| 408 / 413 | `body_timeout`, `body_too_large` | The request body was not received in time, or is over `CC_PROXY_MAX_BODY`. |
| 409 | `cache_miss_cost` | Sending this would lose the prompt cache and cost more; resend with `X-CC-Confirm-Cache-Miss: 1` or change the request. |
| 411 | `length_required` | The body needs a `Content-Length` or chunked framing. |
| 422 | `stale_truncate_risk` | Refused by `CC_STALE_TRUNCATE_ON_RISK=block`; shorten the session or change the setting. |
| 429 | `workspace_quota`, `too_many_auth_failures` | Over a quota or too many failed credentials from one address; wait for `Retry-After`. |
| 500 | `internal_error` | A proxy bug; the detail is in the proxy log under the request id. |
| 502 | `upstream_unreachable`, `upstream_protocol_error`, `upstream_redirect`, `tool_gate_error` | The provider could not be reached, answered something invalid (including a reply that ended before its `Content-Length`), or redirected (never followed). Check `CC_UPSTREAM`, the network and the provider. |
| 503 | `proxy_busy`, `upstream_unavailable`, `attribution_unavailable`, `application_unavailable`, `provider_key_missing`, `secret_guard_unavailable`, `stream_guard_unavailable`, `tool_policy_unavailable`, `workspace_quota_unavailable`, `budget_unavailable`, `replica_not_ready`, `replica_misconfigured` | The proxy cannot take the request now, and it failed closed rather than send it unchecked. Retry shortly; if it persists, the code names the part that is down. `provider_key_missing`: no provider key is configured for the workspace. |
| 504 | `upstream_header_timeout`, `upstream_deadline` | The provider did not answer in time, or the call passed its overall limit. See [configuration.md](configuration.md) for the timeouts. |

MCP servers set to "Act as the caller" refuse a call with `exchange_subject_missing` (no `X-CC-Subject-Token` header), `exchange_subject_invalid` (the user token is expired, for another app or issuer, or unverifiable), `exchange_denied` (the identity provider refused the exchange), `exchange_unavailable` (the identity provider could not be reached; the shared credential is never used instead), `exchange_view_mismatch` (the caller's tool view differs from the approved one; this one is a JSON-RPC error on an HTTP 200 reply, not an HTTP error status) or `server_quarantined` (its definitions changed and await approval); see the [Entra checklist](deployment/obo-entra-checklist.md).

A provider's own error (its status and body) is relayed as it came; it has no proxy `code`. Interim `1xx` replies from
the provider (for example 103 Early Hints) are consumed by the proxy and never reach the client.
