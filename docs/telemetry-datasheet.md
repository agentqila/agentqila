# AgentQila telemetry data sheet

Generated from the field catalog in `crates/cc-telemetry` by `agentqila telemetry datasheet`. Do not edit by hand: a test fails when this file and the catalog differ.

Catalog version: 3

## Scope

This sheet governs the OpenTelemetry (OTLP) export of the AgentQila proxy. v1 exports from the proxy only: in-app guards (ContextInterceptor(rules=...) / RuntimeGuard, cc_wrap, the Node RuleHost) export nothing through it. The one exception is the deprecated in-process CC_OTEL_ENDPOINT path: any ContextInterceptor with it set exports request metrics (client `sdk`) through this same guard.

Data leaves this machine in two ways, both off by default: the OpenTelemetry export governed by this sheet, and the guard's notification channels, a separate channel you configure yourself (see "Notification channels" below).

## What can leave this machine

Telemetry leaves only through OpenTelemetry export (OTLP), which is off by default (`"otel": {"enabled": false}` in cc.config.json). Postgres keeps what it keeps today; this sheet governs only what leaves.

Only the fields below may be exported. Any other field is dropped before it reaches the OpenTelemetry SDK and counted in `cc.otel.dropped`. A value that does not match its kind is dropped and counted too.

### Levels

`otel.level` (one of `error`, `warn`, `info`, `debug`, default `info`) changes how much is sent, never what kind of data: a `local_only` field is not sent at `debug` either. `cc.turn.summary` is one record per request (group by `cc.turn.seq`).

| level | logs | traces | metrics |
|---|---|---|---|
| error | component and export failures | none | yes |
| warn | + guard rule firings, secret block/warn, tool refusals, denials, interruptions and failures | spans only for requests with a warn, block or error | yes |
| info | + one summary record per request (cc.turn.summary) | one span per request (no step events) | yes |
| debug | + approved tool calls | + cc.preprocess and upstream child spans and one cc.step event per component | yes |

### Classes

- `public`: product facts (model, provider, token counts, costs, component names, actions, outcomes).
- `pseudonymized`: correlation ids, sent only as `HMAC-SHA256(key, value)` truncated to 16 hex characters. The key is 32 random bytes in `~/.context-compiler/telemetry.key`, created once with user-only permissions; it is never exported, logged or returned by an API. Pseudonyms are stable per installation. Deleting the file rotates the key, which breaks correlation with older exports. When the key cannot be read or written, pseudonymized fields are dropped, never sent in clear.
- `restricted`: person and host identifiers; dropped like `local_only` unless an export rule names the field, and then sent only as pseudonym, mask, generalised value or ciphertext.
- `local_only`: stays on this machine; never exported at any level.

### Fields

| signal | field | class | from level | kind | allowed values | description |
|---|---|---|---|---|---|---|
| span | `cc.client` | public | warn | enum | `claude_code`, `codex`, `cursor`, `sdk`, `unknown`, `runtime` | Client that sent the request. |
| span | `cc.compression.tokens_saved` | public | warn | int | integer | Tokens CC removed from the request. |
| span | `cc.cost.usd` | public | warn | float | number | Request cost in USD from the provider's usage. |
| span | `cc.outcome` | public | warn | enum | `ok`, `warned`, `blocked`, `error` | Request outcome. |
| span | `cc.proxy.overhead_ms` | public | warn | float | number | Arrival at the proxy to sent upstream, ms. |
| span | `cc.request.id` | pseudonymized | warn | pseudonym | 16 hex characters: HMAC-SHA256 of the local value with this installation's key | Request id, as a pseudonym. |
| span | `cc.run.id` | pseudonymized | warn | pseudonym | 16 hex characters: HMAC-SHA256 of the local value with this installation's key | Run (session or subagent) id, as a pseudonym. |
| span | `cc.streamed` | public | warn | bool | true / false | The response was streamed. |
| span | `cc.tool.outcome` | public | info | enum | `approved`, `failed`, `rejected_user`, `denied_rule`, `denied_hook`, `interrupted` | Tool decision outcome of a tool call span. |
| span | `cc.usage.cache_read_tokens` | public | warn | int | integer | Prompt-cache read tokens. |
| span | `cc.usage.cache_write_tokens` | public | warn | int | integer | Prompt-cache write tokens. |
| span | `gen_ai.conversation.id` | pseudonymized | warn | pseudonym | 16 hex characters: HMAC-SHA256 of the local value with this installation's key | Conversation key, as a pseudonym. |
| span | `gen_ai.operation.name` | public | warn | enum | `chat`, `execute_tool` | chat for the request span, execute_tool for a tool call span. |
| span | `gen_ai.provider.name` | public | warn | enum | `anthropic`, `openai`, `generic` | Upstream provider. |
| span | `gen_ai.request.model` | public | warn | model_name | a model in the price table (dated or bracketed variants map to it, unlisted Claude family members to the family); anything else is sent as `other` | Requested model. |
| span | `gen_ai.response.finish_reasons` | public | warn | enum_list | `stop`, `length`, `tool_calls`, `content_filter`, `error`, `other` | Why the response ended, when the provider reported it. |
| span | `gen_ai.response.model` | public | warn | model_name | a model in the price table (dated or bracketed variants map to it, unlisted Claude family members to the family); anything else is sent as `other` | Model that answered, when the provider reported it. |
| span | `gen_ai.tool.name` | public | info | tool | a built-in tool name, mcp:<server> ([a-z0-9_-]{1,32}, at most 16 servers per exporter (each export guard keeps its own set until restart), later ones as mcp:other), mcp:other or other | Tool of a tool call span, bounded (built-in, mcp:<server>, other). |
| span | `gen_ai.tool.type` | public | info | enum | `function`, `extension` | function for a built-in tool, extension for an MCP tool. |
| span | `gen_ai.usage.cache_creation.input_tokens` | public | warn | int | integer | Input tokens written to the prompt cache (standard name; cc.usage.cache_write_tokens is the same number). |
| span | `gen_ai.usage.cache_read.input_tokens` | public | warn | int | integer | Input tokens served from the prompt cache (standard name; cc.usage.cache_read_tokens is the same number). |
| span | `gen_ai.usage.input_tokens` | public | warn | int | integer | Uncached input tokens the provider billed. |
| span | `gen_ai.usage.output_tokens` | public | warn | int | integer | Output tokens. |
| span | `http.response.status_code` | public | warn | int | integer | Upstream HTTP status. |
| event | `cc.action` | public | debug | enum | `skipped`, `applied`, `warned`, `blocked`, `passed`, `error` | What the component did. |
| event | `cc.component` | public | debug | enum | `attribution`, `provider_policy`, `run_tracker`, `prompt`, `tool_filter`, `budget`, `tool_decisions`, `app`, `llm_ext`, `responses_store`, `ask_first`, `prompt_scoring`, `secret_guard`, `content_moderation`, `pii_vault`, `json_toon`, `html_extract`, `log_collapse`, `bm25_select`, `dictionary`, `dedup`, `compiler`, `stale_truncate`, `checkpoint`, `cache_check`, `runaway_guard`, `rule_actions`, `cache_guard`, `auto_cache`, `debug_hold`, `forward`, `tool_withhold`, `response_scan`, `tool_calls`, `reply_moderation`, `vault_restore`, `usage_record`, `cbe_eval`, `content_store`, `debug_log`, `runs_db`, `otel_export`, `live_feed`, `decision_summary`, `recording` | CC component. |
| event | `cc.duration_ms` | public | debug | float | number | Time the component took, ms. |
| event | `cc.tokens_after` | public | debug | int | integer | Tokens after the component. |
| event | `cc.tokens_before` | public | debug | int | integer | Tokens before the component. |
| metric_attr | `cc.action` | public | error | enum | `skipped`, `applied`, `warned`, `blocked`, `passed`, `error` | What the component did. |
| metric_attr | `cc.client` | public | error | enum | `claude_code`, `codex`, `cursor`, `sdk`, `unknown`, `runtime` | Client. |
| metric_attr | `cc.command_class` | public | error | enum | `npm`, `pnpm`, `yarn`, `pip`, `python`, `pytest`, `cargo`, `go`, `node`, `ls`, `cat`, `grep`, `find`, `rm`, `mv`, `cp`, `mkdir`, `curl`, `docker`, `kubectl`, `make`, `gh`, `npx`, `uv`, `bash`, `sh`, `powershell`, `rg`, `sed`, `awk`, `head`, `tail`, `wc`, `echo`, `cd`, `touch`, `chmod`, `tar`, `wget`, `ssh`, `scp`, `psql`, `terraform`, `dotnet`, `java`, `mvn`, `gradle`, `tsc`, `jest`, `ruff`, `black`, `mypy`, `maturin`, `rustc`, `rustup`, `wasm-pack`, `node-gyp`, `git status`, `git diff`, `git log`, `git show`, `git add`, `git commit`, `git push`, `git pull`, `git fetch`, `git checkout`, `git switch`, `git branch`, `git merge`, `git rebase`, `git reset`, `git restore`, `git stash`, `git clean`, `git tag`, `git remote`, `git clone`, `git init`, `git worktree`, `git rev-parse`, `git blame`, `git cherry-pick`, `git other`, `other` | Bash command class. |
| metric_attr | `cc.component` | public | error | enum | `attribution`, `provider_policy`, `run_tracker`, `prompt`, `tool_filter`, `budget`, `tool_decisions`, `app`, `llm_ext`, `responses_store`, `ask_first`, `prompt_scoring`, `secret_guard`, `content_moderation`, `pii_vault`, `json_toon`, `html_extract`, `log_collapse`, `bm25_select`, `dictionary`, `dedup`, `compiler`, `stale_truncate`, `checkpoint`, `cache_check`, `runaway_guard`, `rule_actions`, `cache_guard`, `auto_cache`, `debug_hold`, `forward`, `tool_withhold`, `response_scan`, `tool_calls`, `reply_moderation`, `vault_restore`, `usage_record`, `cbe_eval`, `content_store`, `debug_log`, `runs_db`, `otel_export`, `live_feed`, `decision_summary`, `recording` | CC component. |
| metric_attr | `cc.field` | public | error | field_name | a catalogued field name, or `uncatalogued` | Dropped field (catalogued name, uncatalogued, or records for a lost batch). |
| metric_attr | `cc.guard.action` | public | error | enum | `warn`, `block`, `stop_session`, `switch_model`, `cap_max_tokens`, `set_effort`, `disable_thinking`, `compress_more`, `add_note`, `notify`, `delay`, `rate_limit`, `max_concurrent_subagents`, `tag`, `advisor_note`, `audit`, `redact` | Rule action. |
| metric_attr | `cc.guard.action_outcome` | public | error | enum | `done`, `shadow`, `overridden`, `skipped`, `wait`, `queued`, `over_warn`, `over_block`, `other` | What happened to the action. |
| metric_attr | `cc.guard.mode` | public | error | enum | `enforce`, `shadow` | enforce or shadow. |
| metric_attr | `cc.guard.outcome` | public | error | enum | `done`, `shadow`, `overridden` | Firing outcome. |
| metric_attr | `cc.guard.rule` | public | error | guard_rule | a built-in guard rule id, else `custom` | Built-in guard rule id, or custom. |
| metric_attr | `cc.guard.trigger` | public | error | enum | `before_request`, `after_response`, `tool_call`, `tool_result`, `tick` | Event the rule ran on. |
| metric_attr | `cc.outcome` | public | error | enum | `ok`, `warned`, `blocked`, `error` | Request outcome. |
| metric_attr | `cc.reason` | public | error | enum | `uncatalogued`, `local_only`, `kind`, `no_key`, `panic`, `rule`, `seal` | Why the field was dropped. |
| metric_attr | `cc.signal` | public | error | enum | `span`, `event`, `metric_attr`, `log_attr`, `resource` | Signal of a dropped field. |
| metric_attr | `cc.tool` | public | error | tool | a built-in tool name, mcp:<server> ([a-z0-9_-]{1,32}, at most 16 servers per exporter (each export guard keeps its own set until restart), later ones as mcp:other), mcp:other or other | Tool, bounded (built-in, mcp:<server>, other). |
| metric_attr | `cc.tool.outcome` | public | error | enum | `approved`, `failed`, `rejected_user`, `denied_rule`, `denied_hook`, `interrupted` | Tool decision outcome. |
| metric_attr | `gen_ai.operation.name` | public | error | enum | `chat` | Always chat. |
| metric_attr | `gen_ai.provider.name` | public | error | enum | `anthropic`, `openai`, `generic` | Upstream provider. |
| metric_attr | `gen_ai.request.model` | public | error | model_name | a model in the price table (dated or bracketed variants map to it, unlisted Claude family members to the family); anything else is sent as `other` | Requested model. |
| metric_attr | `gen_ai.token.type` | public | error | enum | `input`, `output`, `cache_read`, `cache_write` | Token type. |
| log_attr | `cc.action` | public | warn | enum | `skipped`, `applied`, `warned`, `blocked`, `passed`, `error` | What the component did. |
| log_attr | `cc.client` | public | warn | enum | `claude_code`, `codex`, `cursor`, `sdk`, `unknown`, `runtime` | Client. |
| log_attr | `cc.client.version` | public | warn | version | [0-9][0-9A-Za-z.+-]{0,31} | Client version, from the client's own User-Agent header. |
| log_attr | `cc.command_class` | public | warn | enum | `npm`, `pnpm`, `yarn`, `pip`, `python`, `pytest`, `cargo`, `go`, `node`, `ls`, `cat`, `grep`, `find`, `rm`, `mv`, `cp`, `mkdir`, `curl`, `docker`, `kubectl`, `make`, `gh`, `npx`, `uv`, `bash`, `sh`, `powershell`, `rg`, `sed`, `awk`, `head`, `tail`, `wc`, `echo`, `cd`, `touch`, `chmod`, `tar`, `wget`, `ssh`, `scp`, `psql`, `terraform`, `dotnet`, `java`, `mvn`, `gradle`, `tsc`, `jest`, `ruff`, `black`, `mypy`, `maturin`, `rustc`, `rustup`, `wasm-pack`, `node-gyp`, `git status`, `git diff`, `git log`, `git show`, `git add`, `git commit`, `git push`, `git pull`, `git fetch`, `git checkout`, `git switch`, `git branch`, `git merge`, `git rebase`, `git reset`, `git restore`, `git stash`, `git clean`, `git tag`, `git remote`, `git clone`, `git init`, `git worktree`, `git rev-parse`, `git blame`, `git cherry-pick`, `git other`, `other` | Bash command class. |
| log_attr | `cc.component` | public | error | enum | `attribution`, `provider_policy`, `run_tracker`, `prompt`, `tool_filter`, `budget`, `tool_decisions`, `app`, `llm_ext`, `responses_store`, `ask_first`, `prompt_scoring`, `secret_guard`, `content_moderation`, `pii_vault`, `json_toon`, `html_extract`, `log_collapse`, `bm25_select`, `dictionary`, `dedup`, `compiler`, `stale_truncate`, `checkpoint`, `cache_check`, `runaway_guard`, `rule_actions`, `cache_guard`, `auto_cache`, `debug_hold`, `forward`, `tool_withhold`, `response_scan`, `tool_calls`, `reply_moderation`, `vault_restore`, `usage_record`, `cbe_eval`, `content_store`, `debug_log`, `runs_db`, `otel_export`, `live_feed`, `decision_summary`, `recording` | CC component. |
| log_attr | `cc.compression.tokens_saved` | public | info | int | integer | Tokens CC removed. |
| log_attr | `cc.cost.usd` | public | info | float | number | Request cost in USD. |
| log_attr | `cc.guard.action` | public | warn | enum | `warn`, `block`, `stop_session`, `switch_model`, `cap_max_tokens`, `set_effort`, `disable_thinking`, `compress_more`, `add_note`, `notify`, `delay`, `rate_limit`, `max_concurrent_subagents`, `tag`, `advisor_note`, `audit`, `redact` | The firing's first action. |
| log_attr | `cc.guard.actions` | public | warn | int | integer | How many actions the firing carried. |
| log_attr | `cc.guard.mode` | public | warn | enum | `enforce`, `shadow` | enforce or shadow. |
| log_attr | `cc.guard.outcome` | public | warn | enum | `done`, `shadow`, `overridden` | Firing outcome. |
| log_attr | `cc.guard.rule` | public | warn | guard_rule | a built-in guard rule id, else `custom` | Built-in guard rule id, or custom. |
| log_attr | `cc.guard.trigger` | public | warn | enum | `before_request`, `after_response`, `tool_call`, `tool_result`, `tick` | Event the rule ran on. |
| log_attr | `cc.outcome` | public | info | enum | `ok`, `warned`, `blocked`, `error` | Request outcome. |
| log_attr | `cc.request.id` | pseudonymized | error | pseudonym | 16 hex characters: HMAC-SHA256 of the local value with this installation's key | Request id, as a pseudonym. |
| log_attr | `cc.run.id` | pseudonymized | error | pseudonym | 16 hex characters: HMAC-SHA256 of the local value with this installation's key | Run id, as a pseudonym. |
| log_attr | `cc.secret.items` | public | warn | int | integer | How many pieces held secret-looking content. |
| log_attr | `cc.tool` | public | warn | tool | a built-in tool name, mcp:<server> ([a-z0-9_-]{1,32}, at most 16 servers per exporter (each export guard keeps its own set until restart), later ones as mcp:other), mcp:other or other | Tool, bounded (built-in, mcp:<server>, other). |
| log_attr | `cc.tool.gap_ms` | public | warn | int | integer | Previous response end to this request, ms (approval + tool run + client time). |
| log_attr | `cc.tool.interrupted` | public | warn | bool | true / false | The user interrupted the turn. |
| log_attr | `cc.tool.outcome` | public | warn | enum | `approved`, `failed`, `rejected_user`, `denied_rule`, `denied_hook`, `interrupted` | Tool decision outcome. |
| log_attr | `cc.turn.seq` | public | info | int | integer | Turn number within the run. |
| log_attr | `error.type` | public | error | identifier | a code identifier (an exception type name) | Exception type name (never its message). |
| log_attr | `event.name` | public | error | enum | `cc.component.error`, `cc.guard.fired`, `cc.secret.blocked`, `cc.secret.warned`, `cc.tool.decision`, `cc.turn.summary` | Log event name. |
| log_attr | `gen_ai.conversation.id` | pseudonymized | error | pseudonym | 16 hex characters: HMAC-SHA256 of the local value with this installation's key | Conversation key, as a pseudonym. |
| log_attr | `gen_ai.request.model` | public | info | model_name | a model in the price table (dated or bracketed variants map to it, unlisted Claude family members to the family); anything else is sent as `other` | Requested model. |
| log_attr | `gen_ai.usage.input_tokens` | public | info | int | integer | Uncached input tokens. |
| log_attr | `gen_ai.usage.output_tokens` | public | info | int | integer | Output tokens. |
| resource | `deployment.environment` | public | error | slug | [a-z0-9][a-z0-9._-]{0,63} | otel.environment from your own config, when set (e.g. dev, prod). |
| resource | `service.name` | public | error | slug | [a-z0-9][a-z0-9._-]{0,63} | otel.service_name from your own config (default context-compiler). |
| resource | `service.version` | public | error | version | [0-9][0-9A-Za-z.+-]{0,31} | AgentQila version. |

### Metrics

Sent at every level.

| metric | instrument | unit | attributes | description |
|---|---|---|---|---|
| `gen_ai.client.token.usage` | histogram | {token} | `cc.client`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.operation.name`, `gen_ai.token.type` | Tokens per request by type (input, output, cache_read, cache_write). |
| `gen_ai.client.operation.duration` | histogram | s | `cc.client`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.operation.name` | Request duration at the proxy, arrival to response finished. |
| `cc.requests` | counter | {request} | `cc.client`, `gen_ai.provider.name`, `gen_ai.request.model`, `cc.outcome` | Proxied requests by outcome. |
| `cc.cost.usd` | counter | {USD} | `cc.client`, `gen_ai.provider.name`, `gen_ai.request.model` | Spend in USD from provider usage. |
| `cc.compression.tokens_saved` | counter | {token} | `cc.client`, `gen_ai.provider.name`, `gen_ai.request.model` | Tokens CC removed (whole request; not split by component). |
| `cc.proxy.overhead` | histogram | ms | `cc.client`, `gen_ai.provider.name`, `gen_ai.request.model` | Arrival at the proxy to sent upstream. |
| `cc.component.actions` | counter | {step} | `cc.client`, `gen_ai.provider.name`, `gen_ai.request.model`, `cc.component`, `cc.action` | Component steps by action. |
| `cc.tool.decisions` | counter | {call} | `cc.client`, `gen_ai.provider.name`, `gen_ai.request.model`, `cc.tool`, `cc.command_class`, `cc.tool.outcome` | Tool calls by outcome. |
| `cc.tool.decision_gap` | histogram | ms | `cc.client`, `gen_ai.provider.name`, `gen_ai.request.model`, `cc.tool.outcome` | Previous response end to the request carrying tool results (approval + tool run + client time); one value per request, labelled with its most significant outcome. |
| `cc.guard.firings` | counter | {firing} | `cc.guard.rule`, `cc.guard.trigger`, `cc.guard.mode`, `cc.guard.outcome`, `cc.guard.action` | Guard rule firings on every trigger, one per firing (action = the firing's first action); a deferred block taking effect is not counted again. |
| `cc.guard.actions` | counter | {action} | `cc.guard.rule`, `cc.guard.action`, `cc.guard.action_outcome` | Each action of each exported firing, with what happened to it. |
| `cc.otel.dropped` | counter | {field} | `cc.signal`, `cc.field`, `cc.reason` | Fields the export guard dropped. |

### Log events

| event | from level | description |
|---|---|---|
| `cc.component.error` | error | A CC component failed on a request (exception type only); the request continued unchanged. |
| `cc.guard.fired` | warn | One guard rule firing on any trigger (built-in id or custom; trigger, mode, outcome, first action). Shadow firings included; a deferred block taking effect is not exported again. |
| `cc.secret.blocked` | warn | Secret-looking content was blocked (item count only). |
| `cc.secret.warned` | warn | Secret-looking content was sent upstream in warn mode (item count only). |
| `cc.tool.decision` | warn | A tool call was refused, denied, interrupted or failed; approved calls are sent from debug. |
| `cc.turn.summary` | info | One record per request with usage (tokens, cost, savings, outcome); sum by run and turn. |

### Span and event names

- span `chat {gen_ai.request.model}`
- span `chat`
- span `execute_tool {gen_ai.tool.name}`
- span `cc.preprocess`
- span `upstream`
- span event `cc.step`

## Delivery accounting

Proxy OpenTelemetry status includes `exported`, `failed` and `dropped` per trace/log signal.
Spans and logs use bounded application-owned queues; an overflow increments `dropped` immediately,
while backend rejection increments `failed`. Queueing never waits on network I/O. These counters are
process-local and reset on restart; they are not a durable delivery ledger. Metrics are aggregated
by the SDK rather than queued as individual trace/log records, so they report `recorded`, `exported` and
`failed` data points but no queue-drop count. Fields removed by the field catalog are reported separately
as `dropped_fields`, and the settings UI shows queue drops, failures and privacy-filtered fields apart.

## What never leaves

None of the following leaves through the OpenTelemetry export, at any level. Where a guard `notify` channel you configure carries one of them, the line says so.

- User and account ids, e-mail addresses and user names.
- Host names and machine identifiers.
- File paths, repository and project names, working directories.
- Command lines and tool arguments: a Bash command leaves only as its command class (for example `git status`).
- Prompts, responses, tool input and tool output.
- Decision text and detail of CC components; guard rule names, messages, notes and matched metric values (a `notify` rule you configure sends its own name, message and values to your channel: see Notification channels).
- Agent ids, session ids and tool_use ids (run, request and conversation ids leave only as pseudonyms; a `notify` webhook you configure carries the raw session id: see Notification channels).
- Names of custom guard rules (sent as `custom`), raw MCP tool names (sent as `mcp:<server>`) and model names that are not in the price table (sent as `other`) (a `notify` rule you configure sends its own name to your channel: see Notification channels).
- Run tags and the labels of the guard's `tag` action, and the text of `audit` and `advisor_note` actions.
- API keys, auth headers, the `otel.headers` value, webhook URLs and the pseudonym key.

Catalogued `local_only` fields (dropped and counted if anything tries to export them):

- `cc.agent.id` (span): Agent id: never exported.
- `enduser.id` (span): User or account id: never exported.
- `gen_ai.completion` (span): Response text: never exported.
- `gen_ai.prompt` (span): Prompt text: never exported.
- `user.email` (span): E-mail address: never exported.
- `cc.decision` (event): The component's decision text: never exported.
- `cc.detail` (event): The component's detail JSON: never exported.
- `cc.guard.matched` (log_attr): The metric values a firing matched: never exported.
- `cc.guard.message` (log_attr): A guard rule's warn/block message: never exported.
- `cc.guard.note` (log_attr): Text of `audit` and `advisor_note` actions: never exported.
- `cc.guard.rule_name` (log_attr): A guard rule's name (user text): never exported.
- `cc.run.tags` (log_attr): Run tags and `tag` action labels (user text): never exported.
- `cc.tool.name` (log_attr): Raw tool name (MCP names can name private servers): never exported; cc.tool is sent instead.
- `cc.tool.use_id` (log_attr): tool_use id: never exported.
- `file.path` (log_attr): File paths: never exported.
- `process.command_args` (log_attr): Command line and tool arguments: never exported; cc.command_class is sent instead.
- `host.name` (resource): Host name: never exported.

## Notification channels (configured by you, outside this catalog)

- Guard rules with a `notify` action send a message to a channel you configure (`rule_channels`: Slack, Teams or generic JSON webhooks, desktop toasts, the status line). Nothing is sent unless you add such a rule and channel.
- A webhook message carries: the rule's name and id, the raw session (root run) id, the rule's message text (secrets redacted), cost in USD, turns, the matched metric values, the time it fired (`at`, epoch seconds) and the run's dashboard URL (crates/cc-rules/src/notify.rs).
- These messages go to the URL you configured, not through the OpenTelemetry export: this catalog, its levels and its pseudonyms do not apply to them.
- Turning telemetry export on or off does not change notifications; remove the rule's `notify` action or the channel to stop them.

## Embedded SDK upload (to your own control plane, outside this catalog)

- An application that embeds the SDK (`Runtime`, shared mode only) uploads content-free records to the AgentQila dashboard it was configured with (`CC_URL`), over HTTPS, in batches (`POST /api/runtime/records`). They are stored in that install's own database. They do not go through the OpenTelemetry export: this catalog, its levels and its pseudonyms do not apply to them.
- A record is one of: run begin and end (run id, parent run id, project id, conversation id, client label, outcome, request count); usage (request id, model name, input, output and cache token counts, lease id, partial flag; the server prices it, a host never sends a cost); a decision summary (the canonical decision JSON: which checks ran and what each decided, with the principal, workspace and project ids); a step (component, action, duration, token counts before and after); a tool decision (tool key, outcome, reason, direction - model request, reply, stream or tool execute -, asset id); a guard, budget or moderation event (action, rule id, category, severity, count); and per-minute outcome counts.
- Every record is bound by the server to the credential that uploaded it (org, workspace, principal, delegation chain); a record naming another is refused. A value that is not an id, a code, a number or a model name in shape (long, multi-line) is refused.
- Never uploaded: prompts, replies, tool inputs and outputs, PII vault values, system prompts, headers, tokens, provider keys, cost figures.
- Uploaded batches are gzip, at most 1 MiB, retried with an idempotency key; usage is never dropped, telemetry is bounded and counted when dropped. Hosts are listed (process id, language, SDK version, counts) in Account > Workspaces > Runtime.
- There is no setting to turn the upload off: without it the control plane cannot charge the spend. An organization that does not want it leaves the workspace `proxy_only` (the default).
