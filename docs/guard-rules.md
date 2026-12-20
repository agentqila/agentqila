# Guard rules

Guard rules say "when this happens, do that" about your LLM traffic: warn when a session gets expensive, move long
Opus sessions to Sonnet, stop a tool loop, pace subagents, ping Slack. One Rust engine (`crates/cc-rules`) evaluates
them everywhere they run — the proxy, Python apps, Node apps and edge workers — so the same rule gives the same
outcome in each.

## Where rules run

| Host | How | Actions it carries out |
|---|---|---|
| Proxy (Claude Code and other clients) | Safety page on the dashboard, or `"rules"` / `"rule_channels"` in `cc.config.json` | all: blocks return HTTP 400 `invalid_request_error` with `x-should-retry: false` |
| Python apps | `ContextInterceptor(rules=[...], rule_channels=...)`, `RuntimeGuard`, `cc_wrap(client, rules=[...])` | all except what needs a database: tags, advisor notes and audits are not stored; `compress_more` has no effect |
| Node / TypeScript | `require('context-compiler/rules')`: `RuleEngine` (native addon), `RuleHost`, `guardFetch`, `wrapAnthropic` | as in Python, except: records go to your `onRecord` callback, `desktop` channels are not supported, and a throttle wait that fails keeps the subagent slot until the request is done (Python releases it at once) |
| Browser, edge workers, Deno | WASM build of `crates/cc-wasm` (`--features rules`), `RuleEngine` class | decisions and edits; throttle waits are advisory |
| Dashboard rule builder | the WASM build in the browser, the dashboard server when WebAssembly cannot load | validation and summaries only |

The dashboard's Safety page is a rule builder: start from a template or a blank rule, pick metrics and actions from
dropdowns, and see errors and a plain-words summary while you type (checked in your browser by the WebAssembly
build of the engine; by the dashboard server when WebAssembly cannot load). "Preview last 7 days" replays recorded
traffic through the draft rule. Channels and Firings tabs manage notification targets and show what fired.

## Rules that are always on

The built-in rules (see the end of this page) run in every host next to yours. To turn one off or change its
threshold, pass a rule with its `builtin.*` id, for example `{"id": "builtin.session_usd", "enabled": false, ...}`
(`json.loads(engine.rules())` or `engine.rules()` lists them in full shape; copy one and edit it).

Two rules for every host:

- **Fail open.** If the guard itself errors (engine, binding, notification), the request goes out unchanged and the
  error is reported (`req.guard.error` in Python, `onError` in Node). Only a rule's `block` stops a request. An
  **invalid rule set** is a configuration error, not a request error: it is refused when the guard is created
  (`ValueError` from `ContextInterceptor` / `RuntimeGuard` in Python, `RulesError` from `new RuleHost` in Node), so
  you learn at startup. A missing Node addon fails open (`onError`, every request passes).
- **One guard per process.** Create the interceptor / `RuntimeGuard` / `RuleHost` once and reuse it: its counters
  (session spend, turns, subagent slots) live in it. In Python close it on shutdown (`cc.close()`, `with
  ContextInterceptor(rules=...) as cc:`, or `client.cc_close()` for `cc_wrap`): that flushes queued notifications
  and stops its threads (a record/notify worker started on the first rule firing, and the tick thread if
  `start_tick` was called). In Node the tick timer is unref'd; on shutdown `await host.flush()` (pending webhooks)
  and `host.stop()`.
- **Spend uses one price table**, `crates/cc-rules/data/prices.json`. Every Rust cost gate and the Node and WASM
  builds read it, and `cost_tracker.MODEL_PRICING` loads it through the core. To change a price, edit that file and
  `python/tests/data/price_table_golden.json` (a golden test fails until both agree), then rebuild.

## A rule

<!-- rule -->
```json
{"id": "opus-over-50", "name": "Opus over $50 → Sonnet", "enabled": true, "mode": "shadow",
 "on": "before_request", "scope": "session", "filters": {"client": ["claude_code"]},
 "when": {"all": [{"metric": "session.cost_usd", "op": ">", "value": 50},
                  {"metric": "request.model", "op": "starts_with", "value": "claude-opus"}]},
 "then": [{"action": "switch_model", "to": "claude-sonnet-5-5"}, {"action": "notify", "channel": "slack-ops"}],
 "cooldown_s": 600, "priority": 100}
```

| Field | Meaning |
|---|---|
| `id` | Unique, 1–128 characters. `builtin.*` ids are the built-in rules. |
| `name` | Shown on the dashboard and in notifications. |
| `enabled` | `false`: never evaluated. |
| `mode` | `enforce` acts; `shadow` only records what it would have done. Start risky rules in shadow. |
| `on` | The trigger (below). |
| `scope` | What `cooldown_s` / `once` count per, and what a deferred block applies to. |
| `filters` | Lists of `client`, `model`, `subagent_type`; empty = all. |
| `when` | Condition tree: `{"all": [...]}`, `{"any": [...]}`, `{"not": {...}}`, leaves `{"metric", "op", "value"}`; at most 8 levels. |
| `then` | Actions, in order. |
| `cooldown_s` | Minimum seconds between firings per scope instance (default 0). |
| `once` | Fire at most once per scope instance. |
| `repeat` | How often a warning speaks again while the condition holds (below). Default `every_request`. |
| `priority` | Higher runs first (default 100). Two rules changing the same field: the higher priority wins, the other is recorded `overridden`. A block always wins and no edit is applied. |

At most 200 rules. An invalid rule set is refused as a whole and the previous set keeps running; every error names
the rule and the field (for example `when.all[0].value`).

### Repeat

A long session is hundreds of requests (tool calls, subagents), so a warning whose condition keeps holding would
repeat on every one of them. `repeat` says how often it speaks again:

- `{"mode": "crossing", "step": "double"}` — when the watched value first crosses the threshold, then again each
  time it crosses the next step: `"double"` (2×, 4×, 8× the threshold) or a fixed amount such as `"+20"`. Never twice
  at the same level (a value that drops and rises again stays quiet), a jump past several levels warns once, and at
  most once per turn (a crossing in a turn that already warned waits for the next turn). The watched value is the
  condition's number leaf compared with `>=` or `>` (the condition itself or one of its top-level `all` items).
- `"per_turn"` — at most once per turn. A turn is the session's turn: a subagent's requests belong to the turn that
  started it. On `tick` rules only with scope `session` or `subagent`.
- `"every_request"` — every request the condition holds on (the default, and the behaviour before `repeat`).

The levels already warned about are kept per rule and scope instance (`scope`) in the guard's memory; after a proxy
restart a level may warn once more. `crossing` and `per_turn` need a scope that outlives one request (not
`request`). A host that sends no turn number (turn 0) gets no per-turn hold: `per_turn` then acts on every request
and `crossing` still warns once per level.

Which actions follow `repeat`:

- **Held back with the warning:** `warn`, `notify`, `tag`, `advisor_note`. A notification is sent when the warning
  is shown, not on every request.
- **Never held back:** `block`, `stop_session`, every request change (`switch_model`, `cap_max_tokens`, `set_effort`,
  `disable_thinking`, `compress_more`, `add_note`) and every throttle (`delay`, `rate_limit`,
  `max_concurrent_subagents`). A rule with one of these acts on every match; its `repeat` does not apply.
- **Exempt:** `audit` records every match. While the rest of the rule is held back, the audit still runs; the
  firing lists the other actions as `held: repeat` and starts no cooldown or repeat level. The built-in spend and turn warnings (`builtin.session_usd`, `builtin.subagent_usd`,
`builtin.day_usd`, `builtin.session_turns`) default to `crossing` / `double`; the guard's trace step and the run
page's Guard strip show the value against the limit and where the next warning comes ("next warning at $40.00").

### Triggers

- `before_request` — before a request is sent; the only trigger whose rules may change, hold back or block that request.
- `after_response` — after a response, when its usage is known.
- `tool_call` — the model issued a tool call.
- `tool_result` — a tool result was sent back.
- `tick` — every 30 seconds (time-based rules such as idle sessions).

`block` and `stop_session` on the other triggers take effect on the scope's next request.

### Scopes

`request`, `subagent`, `session` (the root run with its subagents), `day`, `global`.

### Operators

`>`, `>=`, `<`, `<=`, `==`, `!=` (numbers; `==`/`!=` also for strings and booleans), `in` (a list), `starts_with`,
`contains`, `matches` (a regular expression of at most 256 characters, checked when the rule is saved).

## Metrics

Request (`before_request`, `after_response`):

| Metric | |
|---|---|
| `request.model` | model name |
| `request.input_tokens_est` | estimated input tokens |
| `request.est_cost_usd` | estimated cost of the request |
| `request.max_tokens` | the request's `max_tokens` |
| `request.tools_count` | tools in the request |
| `request.is_subagent` | the request comes from a subagent |
| `request.client` | client name (`claude_code`, `runtime`, `node`, ...) |
| `request.cache_hit_predicted` | the prompt cache is predicted to hit |
| `request.cache_loss_usd` | predicted cost of re-caching if it misses: the whole cached prefix for a model, system-prompt or tools change and for expiry; for a changed history only the part from the first differing message or tool result onward (the provider still reads the matching prefix before it), so a change near the end prices small |
| `request.cache_loss_cause` | why it misses (`model changed`, `cache expired`, ...) |
| `request.stopped` | the session or run was stopped from the dashboard |
| `request.context_items_json` | context items of type json in the request (a tool output, a document, ...) |
| `request.context_tokens_json` | estimated tokens of those items |
| `request.context_items_html` | context items of type html in the request (a tool output, a document, ...) |
| `request.context_tokens_html` | estimated tokens of those items |
| `request.context_items_code` | context items of type code in the request (a tool output, a document, ...) |
| `request.context_tokens_code` | estimated tokens of those items |
| `request.context_items_diff` | context items of type diff in the request (a tool output, a document, ...) |
| `request.context_tokens_diff` | estimated tokens of those items |
| `request.context_items_table` | context items of type table in the request (a tool output, a document, ...) |
| `request.context_tokens_table` | estimated tokens of those items |
| `request.context_items_document` | context items of type document in the request (a tool output, a document, ...) |
| `request.context_tokens_document` | estimated tokens of those items |
| `request.context_items_logs` | context items of type logs in the request (a tool output, a document, ...) |
| `request.context_tokens_logs` | estimated tokens of those items |
| `request.context_items_yaml` | context items of type yaml in the request (a tool output, a document, ...) |
| `request.context_tokens_yaml` | estimated tokens of those items |
| `request.context_items_text` | context items of type text in the request (a tool output, a document, ...) |
| `request.context_tokens_text` | estimated tokens of those items |
| `request.document_binary` | binary documents in the request (counted, never changed) |
| `request.tool_outputs_ungranted` | tool outputs from tools not granted to the workspace |
| `request.server_history` | a Responses request relies on history the provider holds (`previous_response_id`, `conversation`, an `item_reference` or a stored prompt); false on every other API |
| `request.indirect_injection` | indirect-injection hits (a guardrail injection rule matched text the provider fetched or ran: file-search results, MCP output, code interpreter logs) withheld from this run's replies so far; a rule on it stops the run's next turn |
| `request.mcp_authorization_present` | a Responses `mcp` tool carries `authorization` or headers (the values are never read or recorded) |
| `request.mcp_server_ungoverned` | Responses `mcp` tools whose `server_url` is not a route of an AgentQila MCP gateway |
| `request.builtin_calls_web_search` | web search calls in the Responses request's history (counted, content-free; false on every other API: 0) |
| `request.builtin_calls_file_search` | file search calls in the Responses request's history (counted, content-free; false on every other API: 0) |
| `request.builtin_calls_code_interpreter` | code interpreter calls in the Responses request's history (counted, content-free; false on every other API: 0) |
| `request.builtin_calls_computer` | computer use calls in the Responses request's history (counted, content-free; false on every other API: 0) |
| `request.builtin_calls_mcp` | MCP calls in the Responses request's history (counted, content-free; false on every other API: 0) |
| `request.builtin_calls_image_generation` | image generation calls in the Responses request's history (counted, content-free; false on every other API: 0) |
| `request.builtin_calls_local_shell` | local shell calls in the Responses request's history (counted, content-free; false on every other API: 0) |
| `request.builtin_calls_shell` | shell calls in the Responses request's history (counted, content-free; false on every other API: 0) |
| `request.builtin_calls_apply_patch` | apply patch calls in the Responses request's history (counted, content-free; false on every other API: 0) |
| `request.item_references` | `item_reference` items in a Responses request |
| `request.stored_prompt` | a Responses request uses a stored prompt template (`prompt.id`) |
| `request.response_stored` | a Responses request lets the provider store the response (`store` is not `false`) |
| `request.responses_unknown_fields` | top-level fields of a Responses request that AgentQila does not know (forwarded unchanged; names are not stored) |

Workspace quota facts (read only by the built-in `builtin.workspace_quota` rule; shared mode, counted over every proxy
replica):

| Metric | |
|---|---|
| `workspace_requests_per_min` | the workspace's requests in the current minute |
| `workspace_active_streams` | the workspace's streams open now |

Per scope — each of `session.`, `subagent.`, `day.`, `global.` followed by:

| Suffix | |
|---|---|
| `cost_usd` | spend, with the dashboard's pricing (1-hour cache writes included) |
| `turns` | conversation turns (see [What counts as a turn](#what-counts-as-a-turn)) |
| `requests` | requests |
| `subagents` | subagents started |
| `cache_misses` | prompt-cache misses |
| `retries` | retried prompts |
| `duration_s` | seconds since the first request |
| `idle_s` | seconds since the last request |
| `requests_per_min` | requests in the last minute |
| `cost_per_hour_usd` | spend rate |

Tools:

| Metric | |
|---|---|
| `tool.name` | the tool (`tool_call`, `tool_result`) |
| `tool.loop_repeats` | same tool and input in the last 10 calls |
| `tool.consecutive_errors` | tool errors in a row |
| `tool.duration_s` | how long the tool took (`tool_result`) |

## Actions

| Action | Parameters | What happens |
|---|---|---|
| `warn` | `message?` | The request goes out unchanged; a toast, a line on the run, a log warning or `onWarn`. |
| `block` | `message?` | Not sent: HTTP 400 from the proxy, `GuardBlocked` in Python and Node. |
| `stop_session` | `note?` | Blocks and records a stop; later requests are blocked until you resume it. |
| `switch_model` | `to` | Only on a request that starts a turn (never mid tool loop); then for the rest of that turn. Re-caches the conversation once. |
| `cap_max_tokens` | `max` | Lowers `max_tokens` (never raises it). |
| `set_effort` | `effort` | Only where the request already sets effort. |
| `disable_thinking` | — | Only where the request already uses thinking. |
| `compress_more` | `level` | The proxy's compressor; hosts without one record `skipped: compressor has no level`. |
| `add_note` | `text` (≤ 500 characters) | A `[AgentQila]` text block appended to the last user message; earlier history is never edited. |
| `notify` | `channel`, `template?` | A message on a channel, in the background; never delays the request. |
| `delay` | `seconds` (≤ 60) | Waits before sending. |
| `rate_limit` | `per_min`, `max_wait_s`, `over` | Waits for a free slot in the minute; past `max_wait_s`, `over` (`warn` or `block`) applies. |
| `max_concurrent_subagents` | `n`, `max_wait_s`, `over` | Holds subagent requests beyond `n` in flight. |
| `tag` | `label` | Tags the run (filterable on Runs). |
| `advisor_note` | `text` | A note on the run's Advisor tab. |
| `audit` | — | Records the firing with its matched values. |

Request-changing and throttling actions are only allowed on `before_request`. Waits never exceed 60 seconds in total.
Templates use `{rule}`, `{session}`, `{cost_usd}`, `{turns}`, `{metric_values}`, `{run_url}` and `{message}`.

### Channels

`webhook` (`url`, `format`: `slack`, `teams` or `json`, optional `headers`), `desktop` (Windows toast: the proxy and
Python hosts; other platforms record `skipped: not windows`, and the Node host `skipped: desktop channels are not
supported in Node`), `statusline` (the proxy's status line; `notices` on the Python guard and Node `RuleHost`).
Webhooks time out after 5 s and are retried at most twice; a failure is recorded as `failed: <type>`. URLs are never
shown in full anywhere.

Webhook rate limit: one send per (rule, channel, scope instance) per 60 seconds; a send that fails re-opens its slot
after 10 seconds. The skipped ones are recorded `skipped: rate`. This is the same in the proxy, Python and Node.
Status-line notices are not rate-limited in the Node host.

## What counts as a turn

In Claude Code traffic every user message has role `user`, but only some of them were typed by a person. A turn
(`session.turns`, `builtin.session_turns`, the run's turn number and `cc_runs.turns`) is a **conversation turn**: it
starts on a user message with text and no tool result whose prompt kind (`classify_prompt`, `cc-runs` `text.rs`) is

- `human`: words a person typed (a typed slash command counts), with `<system-reminder>` blocks removed, or
- `agent_message`: a cross-session message from another agent session.

Machine prompts do **not** start a turn: background-task notifications (`<task-notification>`), command output
(`<local-command-stdout>` and friends), `user-prompt-submit-hook` output, "the user hasn't heard from you" nudges,
continued-session summaries and reminder-only messages. They belong to the turn they arrive in; their kind is still
recorded on the request (`prompt_kind`). Agent-message turns stay in the count on purpose, so a loop of agents
messaging each other still reaches the 200-turn limit; the run tracker also keeps the two apart (`human_turns`,
`agent_turns`). A subagent's requests belong to the parent's turn; its first request (the parent's prompt) is never
a human turn. Turn numbers stored before this rule (Claude Code sessions with notifications counted as turns) are
higher than they would be now, so counts are not comparable across the change; the stored number is a floor after a
restart.

## Built-in rules

`builtin.session_usd` (session over $20: warn), `builtin.subagent_usd` ($5), `builtin.day_usd` ($100),
`builtin.session_turns` (200 turns), `builtin.loop` (the same tool call 3 times in 10), `builtin.no_progress`
(5 tool errors in a row), `builtin.cache_loss_usd` (a predicted cache loss of $1 or more), each with a `.block`
variant that is off until you set its threshold, and `builtin.stopped` (blocks sessions stopped from the dashboard;
without a database nothing is stopped, so it never fires in Python and Node apps). They can be edited
(threshold, on/off and, for the warnings, `repeat`), turned off and reset to their defaults, not deleted. The three
spend warnings and the turn warning warn on crossing their limit and at each doubling (`repeat` crossing / double,
rule version 2: 200 turns, then 400, 800 ...); a stored copy without `repeat` gets that default too. Every other
built-in warns on every request (`every_request`).

`builtin.workspace_quota` (shared mode) refuses a request with HTTP 429 `workspace_quota` when its workspace is at a quota set under Account › Workspaces › the workspace › Quotas. Its condition is fixed: `workspace_requests_per_min` (the workspace's requests in the current minute, before this one) or `workspace_active_streams` (its streaming requests open now, before this one) at or over the quota, counted across every proxy replica. It runs for every counted request with a workspace, with or without the guard's other rules.

### Predicted cache loss: what is recorded

The `cache_check` step of a request predicted to miss records, in its detail, `prefix_tokens` (the previous request's
cached prefix), `recache_tokens` (the part predicted to be written again) and `usd`; for a changed history also
`first_diff_index` and `first_diff_kind` (`message`, `text`, `tool_result`, `json`) of the first piece sent
differently, with `prev_pieces` and `cur_pieces` (piece counts). Positions, kinds and counts only, never content.

When the response's usage arrives, the prediction is reconciled: if the response read at least 90% of the previous
cached prefix from the cache, it resolves as `cache_hit` (no loss: the predicted dollars were never spent), else
`cache_missed` with `actual_usd`, the predicted rate on what was not read. The engine returns this as the
after-response outcome's `cache_resolution` (`request_id`, `resolution`, `predicted_usd`, `actual_usd`,
`predicted_tokens`, `prev_prefix_tokens`, `cache_read_tokens`, `cache_write_tokens`, `warned`) in Rust, Python and
Node; the proxy keeps it in the request's `usage_record` step detail, and a run's guard totals leave out the dollars
of a `builtin.cache_loss_usd` warning that resolved as `cache_hit` (the warning still counts).

### Content moderation rules

One built-in rule per category, `builtin.moderation.<category>`, reads `moderation.<category>` (matches of the
Rust lexicon in this request, `cc_safety::moderation`) and also governs the reply: `moderation.hate`,
`moderation.harassment`, `moderation.sexual`, `moderation.sexual_minors`, `moderation.violence`,
`moderation.self_harm`, `moderation.extremism`, `moderation.weapons`, `moderation.drugs`. The condition is fixed
(`> 0`); you choose on/off, shadow or enforce, and the first action: `warn`, `redact` (the matched text becomes
`[moderated: <category>]`) or `block` (the request is refused; in a reply, the rest of the text block is withheld),
followed by `notify`, `tag` or `audit`. Warn, notify and records count only text the conversation had not sent
before; block and redact act on all of it. Defaults: warn for every category; `sexual_minors` always blocks (it
cannot be turned off, shadowed or lowered); `self_harm` warns and notifies the `moderation` channel (the proxy's
status line unless you configure a channel with that id) and can never block or redact. User rules cannot read
`moderation.*` metrics or use `redact`, and a moderation rule takes no filters (it applies to every client, model and
subagent). Firings carry the category, severity, counts and rule, never the text.

What is read: the user's text and tool results of the request (a list-shaped tool result counts as one piece, so it
is warned about once, not on every resend); the string values of the assistant's earlier `tool_use` inputs in the
history (for block and redact only: they are never warned about again); and the reply's text blocks and the string
values of its `tool_use` inputs. Not read: the system prompt, the assistant's earlier text in the history, thinking
blocks, JSON keys, and the block kinds the vault does not cover (documents, search results, `mcp_tool_use` input).
A streamed reply text is cut into pieces with a look-behind and a look-ahead, so a phrase split across chunks is
judged as it would be whole. A streamed `tool_use` input is held until its block ends (so it is judged whole, not in
fragments) and then sent: as it arrived when nothing changed, else in one piece; it is moderated before the vault
restores it. When a rule blocks a
`tool_use` input, the tool receives `{"withheld_by_content_moderation": "<label>"}` instead, which it refuses; a
redact rule replaces the match inside the string value, so the input stays valid JSON. The scan's verdict for a resent piece of 128 bytes or more is cached (a keyed digest of the text,
never the text; at most 50,000 entries and 8 MB per lexicon), so a long conversation is not re-scanned every turn; the
rules' policy is applied to the cached spans, so a rule change takes effect at once and a lexicon change starts with an
empty cache. Guard tool rules see the
vault tokens, not the real values: the values are restored only on the way back to the client.

A floor match (`sexual_minors`) keeps blocking every request that carries it, resent history included, until the
message is removed: press Esc twice (`/rewind`) in Claude Code, or `/clear`. The block message says so when the match
is only in earlier messages. If the moderation decision itself fails but the scan found a floor match, the request is
still blocked; any other failure forwards the request unmoderated (fail open) unless `CC_MODERATION_FAIL=closed`,
which also withholds a reply (text or tool input) whose moderation failed.
`/__cc_status` reports `moderation.degraded` (a failed lexicon override, or errors since start), the error count and
the last error type.

## Examples

Warn once a session passes $30, again at $60, $120 and each doubling, at most once per turn:

<!-- rule -->
```json
{"id": "session-30", "name": "Session over $30", "on": "before_request", "scope": "session",
 "when": {"all": [{"metric": "session.cost_usd", "op": ">", "value": 30}]},
 "then": [{"action": "warn"}], "repeat": {"mode": "crossing", "step": "double"}}
```

Warn at most once per turn while a session runs more than 10 requests a minute:

<!-- rule -->
```json
{"id": "busy-session", "name": "Busy session", "on": "before_request", "scope": "session",
 "when": {"all": [{"metric": "session.requests_per_min", "op": ">", "value": 10}]},
 "then": [{"action": "warn"}], "repeat": "per_turn"}
```

Hard stop for the day (start it in shadow, look at what it would have blocked, then enforce):

<!-- rule -->
```json
{"id": "day-200", "name": "Block after $200 today", "mode": "shadow", "on": "before_request", "scope": "day",
 "when": {"all": [{"metric": "day.cost_usd", "op": ">=", "value": 200}]},
 "then": [{"action": "block", "message": "daily budget reached"}]}
```

Stop a session stuck in a tool loop:

<!-- rule -->
```json
{"id": "loop-stop", "name": "Stop tool loops", "on": "tool_call", "scope": "session",
 "when": {"all": [{"metric": "tool.loop_repeats", "op": ">=", "value": 5}]},
 "then": [{"action": "stop_session", "note": "tool loop"}], "once": true}
```

Pace subagents and cap their answers:

<!-- rule -->
```json
{"id": "subagent-pace", "name": "Pace subagents", "on": "before_request", "scope": "session",
 "when": {"all": [{"metric": "request.is_subagent", "op": "==", "value": true}]},
 "then": [{"action": "rate_limit", "per_min": 20, "max_wait_s": 30, "over": "warn"},
          {"action": "cap_max_tokens", "max": 8000}]}
```

Tell Slack when a run keeps failing its tools:

<!-- rule -->
```json
{"id": "tool-errors-slack", "name": "Tools failing", "on": "tool_result", "scope": "subagent",
 "when": {"all": [{"metric": "tool.consecutive_errors", "op": ">=", "value": 3}]},
 "then": [{"action": "notify", "channel": "slack-ops", "template": "{rule}: {metric_values} — {run_url}"}],
 "cooldown_s": 900}
```

Warm cache about to expire on an idle session:

<!-- rule -->
```json
{"id": "idle-cache", "name": "Cache about to expire", "on": "tick", "scope": "session",
 "when": {"all": [{"metric": "session.idle_s", "op": ">=", "value": 3300}]},
 "then": [{"action": "notify", "channel": "desktop"}], "cooldown_s": 3600}
```

Tag main-agent requests whose model matches a pattern and that carry many tools, or any very large request:

<!-- rule -->
```json
{"id": "big-toolbox", "name": "Large tool lists on Haiku", "on": "before_request", "scope": "request",
 "when": {"any": [{"all": [{"metric": "request.model", "op": "matches", "value": "^claude-haiku-"},
                           {"metric": "request.tools_count", "op": ">", "value": 40},
                           {"not": {"metric": "request.is_subagent", "op": "==", "value": true}}]},
                  {"metric": "request.input_tokens_est", "op": ">=", "value": 150000}]},
 "then": [{"action": "tag", "label": "heavy-request"}, {"action": "audit"}]}
```

## Python apps

```python
from context_compiler import ContextInterceptor, GuardBlocked

cc = ContextInterceptor(session_id=session_uuid, rules=[...], rule_channels=[{"id": "ops", "kind": "webhook", "url": "...", "format": "slack"}])
try:
    req = cc.intercept_request(messages, system, model="claude-opus-5-5", max_tokens=4000)
except GuardBlocked as e:
    print(e.message)            # "Context Compiler guard: ..."
else:
    system, msgs = req          # as before
    resp = client.messages.create(model=req.model, max_tokens=req.max_tokens, system=system, messages=msgs)
    cc.after_response(resp.usage, content=resp.content)
```

`rules=True` reads `"rules"` and `"rule_channels"` from `cc.config.json`; `rule_channels` (a list of
`{id, kind, ...}` or a dict id -> `{kind, ...}`) defaults to the config file's. `RuntimeGuard` is the same engine
without the interceptor, for apps that manage their own runs.

`cc_wrap(anthropic_client, rules=[...])` does all of this inside `messages.create`, and only there:

- It guards the **sync** Anthropic client's `messages.create`, including `stream=True`.
- `messages.stream()`, `messages.batches` and `client.beta.*` are **not** guarded (the first use of `stream` or
  `batches` emits a one-time warning).
- Other clients (async, OpenAI, litellm, ...) are wrapped without the guard and a warning; the rules are not enforced.

Streaming: the before-request checks run as usual and the subagent slot is held until the stream ends (iteration
finishes, fails or the stream is closed). Streamed token usage is **not** counted toward spend or token rules.

Without run tracking (a plain `ContextInterceptor`, no runs), the engine counts turns from the messages, so
`switch_model` and `add_note` apply only on a request that really starts a turn (a user message with text and no tool
results). `compress_more` has no effect outside the proxy (recorded `skipped: compressor has no level`). Any error
in the guard sends the request unchanged; the error is on `req.guard.error` and in the log.

Throttles (`rate_limit`, `max_concurrent_subagents`) wait with `time.sleep` inside `intercept_request` /
`messages.create`. In an **async app** that blocks the event loop for the whole wait (up to 60 s): call the guard
from a worker thread (`await asyncio.to_thread(cc.intercept_request, ...)`), or use rules without throttles there.
If a wait itself fails (an error while polling the slot), the request is sent **unedited** (the turn's edits are
dropped), the failure is recorded, and the subagent slot is released at once.

To read counters yourself: `JsonEngine.status(now, session)` in Python (note the order: time first).

## Node and TypeScript

```js
const { RuleHost, GuardBlocked, wrapAnthropic, guardFetch } = require('context-compiler/rules')

const host = new RuleHost({
  rules,                                                        // or engine: new RuleEngine(rules)
  channels: { 'slack-ops': { kind: 'webhook', url: process.env.SLACK_HOOK, format: 'slack' } },
  onWarn: (m) => console.warn(m),
  onRecord: (r) => store(r),                                    // firings, tags, notes, audits, notify outcomes
  onError: (e) => console.error('guard failed open', e),
})
host.startTick()                                                // tick rules every 30 s
wrapAnthropic(anthropic, host, { runId: sessionId })            // or: fetch = guardFetch(host, { runId: sessionId })
try { await anthropic.messages.create(params) } catch (e) { if (e instanceof GuardBlocked) handle(e.message) else throw e }
```

Build the native addon once with `npm run build:native` in `sdk/nodejs` (needs Rust). Contexts and outcomes use the
engine's snake_case keys (`run_id`, `request_id`, ...). Types are in `rules.d.ts`.

- Streaming: `guardFetch` and `wrapAnthropic` run the before-request checks, and hold the subagent slot until the
  stream ends, fails or is cancelled. Streamed usage is **not** counted toward spend or token rules (there is no SSE
  parsing); non-streamed responses report their usage and tool calls.
- `host.notices` holds the status-line notices; `desktop` channels are not supported in Node.
- If a throttle wait fails (an engine error while polling the slot), the request is sent as the engine last answered
  (a queued request: its original body) and `onError` hears about it; unlike Python, the subagent slot stays held
  until the request completes (`done` / the response), then is released.
- An unread streamed response holds its slot until it is read, cancelled or garbage-collected (a dropped stream is
  released when collected); read or cancel streams you do not need.
- Status call: `engine.status(session, now)` in JS (session first; Python's is `status(now, session)`).
- Without run ids the host cannot tell turns apart; pass `runId` so `switch_model` and `add_note` see real turn starts.

## Browser and edge workers

Build `wasm-pack build crates/cc-wasm --target web -- --no-default-features --features rules` and use the
`RuleEngine` class (JSON text in and out); see `crates/cc-wasm/README.md`. Waits are advisory there: report or
honour `throttle.wait_ms` as your platform allows. `RuleEngine.fromRaw(wasmEngine)` lets the Node `RuleHost`
run the actions for it.

A WASM engine is poisoned by a `WebAssembly.RuntimeError` (a trap): discard it and create a new one, and replay
every setter you had called: `loadRules`, `setStops`, `setBase`, `setDayBase`, `setPrices`, `setDayOffset`. `RuleHost`
does this automatically (the engine returned by `RuleEngine.fromRaw(raw, { create })` remembers its setters and
`revive()` replays them); if you use the `RuleEngine` class directly you must do it yourself. In the WASM class the
status call is `status(session, now)`, like the Node one.

## Same outcome everywhere

`crates/cc-rules/tests/conformance/*.json` lists events and the outcomes they must produce; the suite runs against
the Rust engine, the Python binding, the Node addon and the WASM build.

## Proxy switches

Environment variables read by `proxy/cc_proxy.py` at start (`/__cc_status` reports the guard and tool-decision
switches). The compression level follows each request's own size against its model's context window
(`ContextInterceptor.begin_request`), never the tokens of earlier requests:

| Variable | Effect |
|---|---|
| `CC_PROXY_GUARD=0` | Runaway guard and guard rules off. |
| `CC_MODERATION=0` | Content moderation off (request and reply). |
| `CC_MODERATION_FAIL=closed` | Any moderation error blocks the request (default: fail open, except a floor match is blocked even then). For shared deployments. |
| `CC_MODERATION_LEXICON=<file>` | Extra lexicon entries, one per line: `category<TAB>pattern[<TAB>exclude]`. For lists kept out of the repository (slurs, organisation terms). A bad file is logged and ignored. |
| `CC_PROXY_TRACE=0` | Execution trace off; provider policy is still resolved. |
| `CC_PROXY_TOOL_DECISIONS=0` | Tool decision recording off. On by default: each request's newest tool results are classified (approved, rejected, denied, failed; command class; approval gap), stored in `cc_tool_decisions` with Postgres and exported with OpenTelemetry export on, never command text or tool content. With neither Postgres nor export, nothing is classified (`/__cc_status` reports `recording` and `exported`). |
| `CC_COMPILE_CACHE_MB` | Size of the compile result cache (default 64; 0 turns it off). Claude Code resends the whole conversation, so resent items come from this cache with the bytes sent before; new items are computed in parallel first. `/__cc_status` reports it as `compile_cache` (hits, misses, evictions, entries, bytes). |
| `CC_GAIN_GATE_PCT`, `CC_GAIN_GATE_TOKENS` | The compiler skips an expensive pass whose best possible saving under the quality floor is below this percentage of the item (default 1) and below this many tokens (default 50); the Compiler step lists such passes as gated. |
| `CC_PROXY_CAPTURE_DECISIONS=1` | Dev only: unmatched tool error texts, redacted and cut to 400 characters, go to `~/.context-compiler/decision-samples.jsonl` (`CC_PROXY_CAPTURE_PATH` overrides it) to confirm denial wording. Never commit that file. |
