# Data map: every table

The [works-council profile](privacy/works-council-profile.md) disables this proxy's activity database, packet history, dashboard push, trace/OTel, logs and persistent checkpoints. It does not remove historical records or change other clients, services or providers. See the [reviewed access/erase workflow](privacy/data-subject-requests.md) for scoped activity export/deletion and mandatory manual coverage review, and the [GDPR map](privacy/gdpr-article-map.md) for responsibilities.

Pilot readiness item 3, the last row ("every table and column that can hold content, in one place": see
pilot-readiness.md). The other three rows of that item each document one slice of this —
what the proxy stores and the switch for it ([security.md, "What is stored"](security.md#what-is-stored)), what
leaves the machine ([telemetry-datasheet.md](telemetry-datasheet.md)), and which release added which table
([compatibility.md, "Database schema"](compatibility.md#database-schema)). This page is the index across all of
them, one row per table, so "does this table hold content" never needs a re-read of the source to answer.

**Content** here means prompt text, model output, tool input/output, or anything else a user or agent wrote that
could carry secrets or PII. An id, a count, a timestamp, a boolean, a keyed digest, a reason code or a fixed label
is not content, however the column is typed (`TEXT` and `JSONB` hold plenty of code-chosen strings and structure
that are never user content).

Every classification below was checked against the write site in this tree, not guessed from the column name or
type; the file and function are given so it can be re-checked after a change. A table with no listed write site in
production code (only in tests, or never constructed) is marked **unwired**: its columns are whatever the schema
allows, but nothing in a running install puts a row there yet.

## Tables that hold content, by design

Content privacy modes (Standard, Encrypted, Sealed; [security.md](security.md#content-privacy-modes-standard-encrypted-sealed))
change what the first six rows below hold: in Encrypted the text columns hold `ccenc1:` ciphertext (the label columns
`cc_runs.title` and `cc_spans.metadata.prompt` hold a `[SEALED chars=N h=...]` view), in Sealed they hold that view
only. `cc_runs.privacy_mode` and `cc_privacy_settings` (mode names, scope, who changed it, and two nullable booleans `capture_tool_commands` and `allow_tool_command_capture`) hold no content.

| Table | Column(s) | What, and the switch | Reference |
|---|---|---|---|
| `cc_content` | `request`, `response` (redacted; vault tokens when the PII vault is on) | Prompts, responses, tool output. Off by default; `CC_PROXY_STORE_CONTENT=1`. Also holds, only when an admin turns it on, a shell tool's command: rows with `source_type='tool_command'` whose `packet_id` is the tool span id. Default off; see [Tool commands](security.md#tool-commands-command-head-and-opt-in-capture) | [security.md](security.md#what-is-stored) |
| `cc_spans` | `command_head` | Not content: the allow-listed executable and subcommand of a shell tool span (for example `cargo test`); heads come only from allow-listed segments, at most 3 joined with ` ; `; chosen by the Rust allow-list in `cc-safety`; never an argument, path, flag value or secret. NULL on other spans and on older rows. Always on | [security.md](security.md#tool-commands-command-head-and-opt-in-capture) |
| `cc_runs` | `title` | A short run title taken from the prompt, secrets and PII replaced first | [security.md](security.md#what-is-stored) |
| `cc_spans` | `metadata` (`.prompt`, ≤200 chars) | Turn prompt preview, same redaction as `cc_runs.title` | [security.md](security.md#what-is-stored) |
| `cc_prompt_versions` | `text` | Full system/domain/user prompt text, secrets redacted (PII is not replaced here). Off unless `"prompt_scoring": {"enabled": true}` | [security.md](security.md#what-is-stored) |
| `cc_prompt_scores` | `findings` (the `quote` field) | The clarity judge copies the exact prompt text it flagged into `quote` (`prompt_scoring/judges.py`: "Every \`quote\` must be copied exactly from the prompt"); only runs when prompt scoring is on | [security.md](security.md#what-is-stored) |
| `cc_pii_vault` | the vault's encrypted value column | Detected PII, encrypted at rest (`CC_ENCRYPTION_KEY`); tokens elsewhere reference it, never the value | [security.md](security.md#what-is-stored) |
| `cc_dataset_rows` | `input_text` | Eval dataset rows, entered through the dashboard's eval feature — the point of the table is to hold the text under test | — |
| `cc_ab_tests` | `query` | The query compared with/without AgentQila, for the same reason | — |
| `cc_annotations` | `note` | A human reviewer's free-text note on a span, typed in the dashboard | — |
| `cc_eval_items` | `item` | Outcome-evaluation golden items (input, reference answer, context): the user's own goldens, entered by import; the point of the table is to hold the text under test | [eval.md](eval.md) |
| `cc_eval_labels` | `reason` | A reviewer's one-line reason for a label, secrets replaced before it is stored | [eval.md](eval.md#datasets-from-traces-synthetic-cases-and-human-review) |
| `cc_eval_item_reviews` | `provenance` | Review state of a draft golden (draft, approved, rejected) with ids, counts, generator, model, seed and cost; no text | [eval.md](eval.md#datasets-from-traces-synthetic-cases-and-human-review) |
| `cc_eval_outputs` | `output`, `context`, `tool_calls` | What the system under test answered for a golden item, stored through the privacy core (secrets replaced); `NULL` in Sealed mode and for a client profile with content storage off | [eval.md](eval.md) |
| `cc_eval_scores` | `reason` | The judge's one-sentence reason (or the first 200 characters of an unparseable reply); `NULL` in Sealed mode and for a client profile with content storage off. The other columns (score, judge model, rubric id and version, dataset id and version, cost) are not content | [eval.md](eval.md) |

Operator/admin free text, not model or prompt content, but still worth knowing it is free-form:

| Table | Column(s) | What |
|---|---|---|
| `cc_assets` | `description` | An admin's description of a registered tool/asset (catalog R1) |
| `cc_projects` | `name` | A workspace admin's (or the system's, for personal projects) project name, like workspace names |
| `cc_handoff_operator_events` | `reason` | An operator's stated reason for clearing the handoff blocked set (`handoff_governance.py::clear_blocked`) |
| `cc_idp_settings` | `provider_name`, `issuer`, `client_id`, `client_secret_ref` | An admin's identity-provider settings (`idp_store.put_settings`). `client_secret_ref` is a reference (`env:CC_OIDC_<NAME>` or `file:...`), never the secret itself; the other fields are short admin-typed strings |
| `cc_idp_user_attrs` | `user_name`, `email` | A person's name and work email as the identity provider sent them (SCIM or sign-in): personal data about staff, not model content |
| `cc_connectors` | `name`, `host`, `client_id`, `client_secret_ref` | A Databricks connector's settings ([connectors.md](connectors.md)). `client_secret_ref` is a reference (`env:CC_DBX_<NAME>` or `file:...`), never the secret; the rest are short admin-typed strings |
| `cc_connector_nodes` | `source_full_name`, `owner`, `comment` | What the mirror copies from Unity Catalog: a securable's full name, its owner (a user or group name) and its comment (free text an owner wrote in Databricks, up to 500 characters). Metadata only; no table data is ever requested |
| `cc_mcp_servers` | `endpoint`, `credential_ref`, `credential_header` | An MCP gateway row ([mcp-gateway.md](mcp-gateway.md)): an https URL and a header name an org admin typed, and a reference (`env:CC_MCP_SECRET_<NAME>` or `file:...`), never the secret itself |
| `cc_mcp_snapshots` | `snapshot` | The tool and prompt **definitions** (names, descriptions, input schemas, annotations) and instructions a remote MCP server published, as a probe observed them and kept for review (at most 20 observations plus the approved one per server, up to 1 MiB each). Server-authored definitions, not user or model content; no tool arguments or results are ever read |
| `cc_a2a_agents` | `card_url`, `credential_ref`, `credential_header` | An A2A gateway row ([a2a-gateway.md](a2a-gateway.md)): an https card URL and a header name an org admin typed, and a reference (`env:CC_A2A_SECRET_<NAME>` or `file:...`), never the secret itself |
| `cc_a2a_cards` | `card` | The Agent Card (and extended card) a remote A2A agent published, as a probe observed it, kept for review (the approved card plus the last 20 observations per agent, up to 1 MiB each): names, descriptions, skills and examples, interfaces, schemes, extensions. Agent-authored metadata, not user or model content; no message, artifact or task content is ever stored |
| `cc_a2a_push_configs` | `url`, `auth_scheme`, `auth_credential` | A caller's push webhook URL (an https URL on `CC_A2A_PUSH_ALLOWED_HOSTS`), its auth scheme name, and its credential and notification token **sealed with the vault key** (AES-256-GCM, unreadable without `CC_ENCRYPTION_KEY`). The token AQ gives the upstream is `token_hash` (SHA-256) only |
| `cc_gateways` | `name`, `base_url`, `admin_url`, `log_credential_ref`, `default_key_ref`, `default_virtual_key_ref`, `portkey_config_id`, `litellm_key_header_name`, `assertion_secret_ref`, `source_cidrs` | A Portkey or LiteLLM gateway row ([gateways.md](gateways.md)): names, URLs, a header name, network ranges an org admin typed, and references (`env:CC_GW_SECRET_<NAME>` or `file:...`), never the secret itself (`gateway_store.secret_ref_allowed` refuses a pasted value). `portkey_config_id` is a Portkey config id, not a secret |
| `cc_gateway_workspace_keys` | `key_ref`, `virtual_key_ref` | A workspace's managed gateway credential **references** (same rule as above; `gateway_store.set_workspace_key`) |
| `cc_connector_unmatched` | `source_principal` | The Databricks user, group or service principal name that matched no AQ principal: personal data about staff, not model content |

## Tables confirmed content-free

Everything else: ids, enums/reason codes, counts, booleans, timestamps, prices and token/byte counts, or a keyed
digest. Grouped by area; the comment or write site that was checked is given where the table's purpose might
suggest otherwise.

**Content privacy modes:** `cc_privacy_settings` (a scope, one of three mode names (empty on a row that only carries the command-capture flags), two nullable command-capture booleans, who changed it and when; `cc_runs.privacy_mode` is a mode name).

**Key management (BYOK):** `cc_org_keys` (per organization: provider, key reference such as an ARN or URL, key version, active or disabled, non-secret settings, who changed it and when). No key, data key or credential is stored; envelope values (`ccenc2:`) in the content columns carry the key id, version and the wrapped data key.

**Catalog and governance (R1/R2):** `cc_organizations`, `cc_catalogs`, `cc_namespaces`, `cc_catalog_grants`,
`cc_catalog_meta`, `cc_run_namespaces`, `cc_namespace_budgets`, `cc_principals`, `cc_group_members`,
`cc_workspaces`, `cc_workspace_members`, `cc_workspace_bindings`, `cc_workspace_tokens` (a token's hash, never the
token itself), `cc_run_workspaces`, `cc_project_members`, `cc_project_bindings`, `cc_run_projects` (project and conversation ids only), `cc_org_settings`, `cc_auth_meta`, `cc_dataplane_replicas`, `cc_auth_events`,
`cc_schema_migrations`, `cc_tool_policy`, `cc_tool_access_decisions`, `cc_tool_access_minutes`.

**Identity (R3):** `cc_group_mappings` and `cc_org_role_mappings` (provider group id to workspace/role), `cc_scim_tokens`
(a token id and its SHA-256 hash, never the token), `cc_service_credentials` (client id and SHA-256 hash of the secret),
`cc_device_codes` (SHA-256 of the device code, a short user code, status, principal and workspace ids; short-lived),
`cc_break_glass` and `cc_sso_accounts` (usernames and principal ids). `cc_idp_settings` and `cc_idp_user_attrs` are
listed above because they hold admin or staff text.

**Connectors (R3 Databricks mirror):** `cc_node_labels` (a AQ node id, a label of at most 64 characters from
`[a-z0-9_.:=-]` and its source, `connector:<id>` or `manual`; labels come from Unity Catalog tags) and
`cc_connector_runs` (run id, connector id, times, outcome, error code, counts added/changed/removed/skipped, and
`notes`: code-chosen `reason=count` pairs such as `tags_unavailable=3`). `cc_connectors`, `cc_connector_nodes` and
`cc_connector_unmatched` are listed above because they hold admin or source text. Mirrored grants are rows of
`cc_catalog_grants` with `granted_by = 'connector:<id>'`.

**MCP gateway (R3):** `cc_mcp_sessions` (SHA-256 of the gateway session id, server, workspace, principal and
credential ids, the upstream session id, times). `cc_mcp_servers` and `cc_mcp_snapshots` are listed above because
they hold admin text and server-published definitions. Gateway decisions are rows of
`cc_tool_access_decisions` (phases `mcp_list`, `mcp_call`) and `cc_tool_access_minutes`: ids, tool keys and
reason codes.

**A2A gateway (R4):** `cc_a2a_tasks` (gateway task id, agent, workspace, origin principal, the chain's principal ids
and its digest, depth, the upstream task id, context id, caller and task run ids, state, times, message and byte
counts, limits, the last refusal code), `cc_a2a_contexts` (the context id mapping), `cc_a2a_tickets` (SHA-256 of the
ticket, task, workspace, chain ids, depth, audience, auth epoch, lineage hashes, expiry). `cc_a2a_agents`,
`cc_a2a_cards` and `cc_a2a_push_configs` are listed above. Gateway decisions are rows of `cc_tool_access_decisions`
(phases `a2a_card`, `a2a_call`, key `a2a__<agent>`) and `cc_tool_access_minutes`: ids, keys and reason codes. Handoff
imports at the gateway use `cc_single_use` kind `handoff` (a keyed digest of the package id).

**Gateways (R3):** `cc_gateway_keys` (a gateway key token's id and its gateway id; the key itself is a `cc_workspace_tokens` hash),
`cc_request_gateways` (request id, gateway id, direction, the gateway's call or trace id, how AQ's request id was merged,
the provisional cost in micro-dollars, the cache-hit flag, `relay_of`, time: written by `GatewayUpstream.record` and
`GatewayInbound.record`), `cc_gateway_costs` (what `cc_rules::reconcile::parse_logs` allow-lists from a gateway's log: row and
call ids, the AQ request id, model, token counts, cost in micro-dollars, currency, error code, cache flag, time, the matched
request id and class; messages, responses, other metadata, user ids, key aliases and key hashes are dropped before Python
sees a row) and `cc_gateway_reconciliations` (per gateway, direction and window: totals, class counts, up to 256 KiB of
discrepancies by request id and class, verdict, error code). `cc_gateways` and `cc_gateway_workspace_keys` are listed above
because they hold admin text. `cc_request_gateways`, `cc_gateway_costs` and `cc_gateway_reconciliations` are kept 90 days, fixed.

**Context types (R3):** no new table. `cc_workspace_runtime` gains a nullable `context_budgets` JSONB column: the
workspace's token budgets (`tool` with per-tool-name numbers, `code`, `document`, `table`; numbers 200 to 200,000 or
null), written by `put_context_budgets` in `workspace_store.py` and audited as `context_budgets.set` (old and new
values, numbers and tool names only). Tool names are the names the admin typed, not content from requests. New rule
facts, computed per request by `cc_compiler::request::context_summary` and never stored as rows: `context_tokens_<kind>`
and `context_items_<kind>` (a count and an estimated token total per kind), `tool_outputs_ungranted` (a count) and
`document_binary` (a count). They appear only as counts in the `runaway_guard` step detail (`context`, and
`tool_output_ungranted: {count, tools}` with tool names already in the trace). No request text, tool output or `[cc: ...]`
note text is stored.

**Responses API (R4), policy and state facts:** `cc_workspace_runtime` gains a nullable `responses_policy` JSONB
column: two switches, `server_history` (`allow` or `refuse`) and `store` (`allow` or `no_store`), written by
`put_responses_policy` in `workspace_store.py` and audited as `responses_policy.set` (old and new switch values only).
It rides in the policy bundle as `responses` (`{v: 1, ...}`, absent means both allow). New rule facts, computed per
request by `cc_shape::responses::request_facts` and never stored as rows: `server_history` (a boolean), `item_references`
(a count), `stored_prompt` and `response_stored` (booleans) and `responses_unknown_fields` (a count). The trace gets two
content-free records: the `secret_guard` step detail `history: "server_held"` with which forms were present (booleans and
an `item_references` count; never an id or a prompt) and the `responses_store` step (`stored`, `background`, `forced_off`).
No response id, prompt, item or conversation id is stored.

**Responses API (R4), run chain:** `cc_response_chain` (`workspace_id`, `response_hash` the first 16 bytes of the SHA-256 of the
reply id, `conv_key` the 16-character conversation key, `run_id`, `created_at`) maps a Responses reply to its run so a turn
that sends only `previous_response_id` joins that run on any replica. Hashes and ids only; no text, no raw response id.
Read through and written through like the checkpoint store (row-level security "direct"), readers ignore rows older than
30 days and the writer prunes them. Write site: the chain map in `runs.py` (schema in `catalog_store.py`). `cc_llm_usage` gains the boolean column
`estimated` (default false): true when a streamed Responses call was charged on the proxy's estimate. New content-free trace
detail: `response_scan` carries `indirect_injection {count, rules}` and `builtin_calls` (counts and rule names only).
See [responses-api.md](responses-api.md).

**Proxy hardening, stream completion (D5/D10):** `cc_llm_usage` gains three nullable columns, not content: fixed status words. `completion` (`complete`, `incomplete`, `failed`, `blocked`, `client_gone`), `termination` (`terminal_event`, `missing_finish_reason`, `eof`, `client_disconnect`, `upstream_error`, `idle_timeout`, `deadline`, `provider_incomplete`, `policy_block`, `parse_error`) and `usage_basis` (`measured`, `partial`, `estimated`, `missing`). Decided by `cc_proxy_core::completion`; NULL on rows recorded before the columns existed.

**Proxy hardening, the recording outbox (D7/D8):**
- `cc_llm_usage.idem_key VARCHAR(80)`: a key unique per call, from `cc_proxy_core::outbox` derive_key with a uuid
  discriminator. It is not content. Its unique index (`ux_cc_llm_usage_idem_key`) is created CONCURRENTLY at proxy
  start. NULL on rows recorded before the column, or while that index is not valid.
- The local outbox file (`CC_OUTBOX_DIR`, one per replica; `0600` on POSIX) holds the usage rows and decision rows
  (`cc_guard_events`, `cc_guardrail_events`, `cc_breakpoint_events`) the database could not take, until they are
  replayed:
  - usage rows: their columns (numbers and labels);
  - decision rows: a content-minimal copy (guard message scrubbed and clipped to 200 characters, guardrail detail
    dropped, breakpoint detail numeric and boolean only).
- Nothing else is written there. See `docs/configuration.md`.

**Output timing (time analytics):** `cc_llm_usage` gains four nullable columns: `thinking_ms`, `answer_ms`, `tool_request_ms`
(integer milliseconds) and `output_timing_basis` (`measured` or `estimated`, or NULL). Not content: milliseconds and a fixed
label. NULL on older rows and when a call was not timed. Write site: `proxy/cc_proxy.py _record_llm_usage` writes them when the stream was
measured (`output_timing_basis = 'measured'`); live only after the proxy is restarted on this build. Readers that name their columns are unaffected.

**Embedded SDK (R3):** `cc_workspace_runtime` (a workspace's placement, bundle lifetime and largest lease, who changed it
and when), `cc_runtime_hosts` (a host's random id, its principal and workspace ids, SDK language and version, core
build, times and record counts: no host name, address or path), `cc_budget_leases` (lease id, workspace, host id,
period, micro-dollar amounts, state and times), `cc_runtime_charges` (the (workspace, request id) key that makes a
charge happen once, the model name, token counts and the server's price: no text), `cc_runtime_batches` (an upload's
idempotency key, accepted and refused counts; kept 7 days) and `cc_runtime_meta` (SHA-256 digests of the settings that
come from outside the database, so a change moves the epoch). Server-priced embedded usage is charged to `cc_budget_ledger` under the replica id `embedded` (one row per workspace
and period, next to the proxy replicas' rows), and an expired lease's unused part is charged there in full. An
embedded host's records land in the existing tables:
`cc_runs`, `cc_run_workspaces`, `cc_run_projects`, `cc_llm_usage`, `cc_trace_steps` (the decision summary and content-free
steps), `cc_tool_access_decisions`, `cc_tool_access_minutes`, `cc_guard_events` and its workspace link,
`cc_budget_events` and `cc_auth_events` (a host's per-minute outcome counts as `host_<label>`), through
`cc-embed::ingest`'s allow-lists (ids, codes, numbers and model names; a content-shaped string is refused). An embedded
run has no title. See [embedded-sdk.md](embedded-sdk.md) and
[telemetry-datasheet.md](telemetry-datasheet.md#embedded-sdk-upload-to-your-own-control-plane-outside-this-catalog).
Leases and charges are kept at least 62 days.

**Framework middleware (R5):** no new table. `cc_tool_access_decisions.phase` gains a fifth value, `execute` (the others
are `request`, `reply`, `mcp_list` and `mcp_call`): the check an agent framework's middleware makes in the application's
process just before a tool runs ([framework-middleware.md](framework-middleware.md)). A row holds the tool key, the
outcome (`allowed` or `withheld`), the reason code, the run id, the policy version and the asset id when known; never the
tool's arguments or result. A streamed reply's withheld call keeps phase `reply` (direction `stream`). Withheld `execute` rows are stored, and all
outcomes count in `cc_tool_access_minutes`. A framework run is one `cc_runs` row (an
id `fw_` + 32 hex; its sub-agents and handoffs share it). A run's conversation id is a keyed digest of the framework's
thread id (`fw` + 30 hex); the thread id itself is held only in the application's own memory and checkpointer, which are
not AgentQila's data. The Claude Agent SDK's loopback relay keeps nothing on disk and stores no request content;
its counters (governed tokens per CLI session, refusals) are in the process only.

**Budgets and cost (R2 slice 4):** `cc_workspace_budgets`, `cc_cost_settings`, `cc_budget_ledger`,
`cc_budget_events`, `cc_guard_event_workspaces`, `cc_llm_usage`. Department budgets (2026-11-24): `cc_department_budgets`
(limit, warning percent, enforcement per department; ids and numbers only). Alert channels carry a scope
(`cc_rule_channels.scope_kind/scope_id/fallback_only/route`); see `docs/superpowers/specs/2026-11-24-admin-scope-ladders.md`.

**Prompt scoring linkage (not the prompt text itself):** `cc_prompt_usage` — span/hash/kind/conversation/run ids
only (`PromptStore.record_usage`); the text lives in `cc_prompt_versions` above.

**Turn repair** (its own schema, created lazily by `runs_turn_repair.py` rather than the main `SCHEMA_SQL`/
`catalog_store.ensure_schema` pair the reproduction script below runs — so it is not among the 94 that script
finds): `cc_turn_repairs` (run id, epoch, turn offset, applied time), `cc_turn_repair_meta` (one row, a cutoff
timestamp). Ids and timestamps only.

**Handoff governance:** `cc_handoff_decisions.record` — the decision record is documented as never holding
content: "items are named by id and keyed digest, findings by type and count" (`crates/cc-handoff-gov/src/record.rs`
header, `DecisionRecord`/`Finding`/`ItemOutcome`).

**Outcome evaluation:** `cc_eval_labels` (a person's 0/1 or 1-5 label per judged cell, the judge's own label at the time, labeller name, rubric id and version, judge model: no text), `cc_eval_scores.trace_ref` / `client` / `agent` (production scores name the trace they judge by id, and its client and agent), `cc_quality_alerts.source` / `client` / `metric` / `workspace_id` (judged-score drift alerts: names and numbers), `cc_eval_datasets` (name, version, set hash, count), `cc_eval_runs` (dataset and judge identity, target label and config, git SHA, spend and cap, status) hold no prompt or model content; `target_config` is free-form JSON the user passes (model name, prompt hash, temperature), not request content.

**Guard and rules:** `cc_guard_events.message` — built from a fixed template, `f"{PREFIX}{reason} — {how}"`
(`guard.py::message`), never the triggering text. `cc_rule_firings.matched` — holds the rule's watched *numeric*
values (spend, turn count, etc.) via `matched_values()` (`crates/cc-rules/src/engine.rs`), not prompt or reply
text. `cc_guard_settings`, `cc_guard_stops`, `cc_rule_channels`, `cc_rule_meta`, `cc_rules`, `cc_quality_alerts`.

**Tool decisions and attachments:** `cc_tool_decisions` — tool name, command class, outcome, gaps and request ids
only; no tool arguments or results. `cc_attachment_events` — media type, size, digests of the name and reference,
estimate method/status; never the attachment's bytes.

**Client-reported tool events:** `cc_client_tool_events` — what a client's hook or wrapper says ran: client, client version, tool name (bounded), command class, phase, duration, tool_use_id and a digest of the client's session id (never the id); no command text, arguments, paths or output. The record is validated in Rust (`crates/cc-telemetry/src/client_event.rs`, `docs/client-tool-events.md`); best effort, not signed; local database only, not exported.

**Execution trace:** the shared-mode `decision_summary` row's `detail` is the request's canonical decision JSON
(`cc_telemetry::decision_summary`): the person and workspace ids, the project id, the allowed and withheld tool keys with
reason codes, the budget action and reason, guard and moderation rule ids, and whether the request was forwarded; the identity
method, timings and ids are excluded by construction. `cc_trace_steps.decision`/`.detail` — every call site passes a status sentence built from
fixed words and counts ("3 denied, 1 pass", "HTTP 200", "tool gate failed closed (...)"), run through
`redact_secrets()` and truncated to 500 chars before the row is written (`trace.py::step`); `detail` carries the
same kind of structured counts (e.g. `{"counts": {...}, "gap_ms": ...}`). Exceptions are recorded by exception
type name only, "since driver errors can carry DSNs" (`trace.py` module docstring).

**Content moderation and CBE:** `cc_cbe_evaluations` — scores, counts, flags, labels only, built by
`cc_observe::cbe::content_free_breakdown` ([security.md](security.md#what-is-stored)); content moderation records
hold counts, categories, severities and rule references, never the matched text (same section).

**Compile checkpoint (C3 R3, shared mode only; [cache-recovery.md](cache-recovery.md)):** every column is an id,
a code, a count, a timestamp or a keyed digest; no prompt text, ciphertext or unkeyed hash of text is ever written
(checked by `test_checkpoint_no_content.py` over every column). Written by `checkpoint_pg.py` (flush thread, 1 s).
Retention: `expires_at` is 2 h after the conversation's last request (`CC_CHECKPOINT_TTL_S`, 600 to 172,800 s), swept
every 5 minutes; rows of another compiler fingerprint go after 10 minutes unused; deleting the workspace cascades.
- `cc_checkpoint_conversations`: `org_id`, `workspace_id`, `namespace`, `scope_id` (16-byte keyed digest of namespace,
  workspace and conversation key), `compat` (16-byte compiler fingerprint), `model` (a model id, at most 128 characters
  of `[A-Za-z0-9._:/@-]`), `uses_1h`, `last_used_at`, `expires_at`, `pin_count`.
- `cc_checkpoint_pins`: `workspace_id`, `namespace`, `scope_id`, `item` (16-byte keyed digest of the item's input and
  switches), `level` (0 to 3), `mask` (kept sentence positions, a bitmap of at most 327,685 bytes, or empty), `out`
  (16-byte keyed digest of the bytes sent), `created_at`.
- `cc_checkpoint_seen`: `workspace_id`, `namespace`, `scope_id`, `instance`, `last_order` (length and two keyed digests
  of the last request's first and last piece, at most 1 MiB), `seen` (sorted keyed piece digests, at most 1 MiB),
  `updated_at`.
The local-mode store is a file, not a table: the same fields in `~/.context-compiler/checkpoint/` (see
[security.md](security.md#compile-checkpoint)).

**Scale-out (C3 R3, shared mode only; [deployment/scale-out.md](deployment/scale-out.md)):** every column is a scope
name, a key, a replica id, a number, a timestamp or a keyed digest; none holds a prompt, a tool argument, a credential
or a raw nonce. Platform tables: only replicas read them (the tenant role has no grant), and they are swept, so they
stay small.
- `cc_counter_windows`: `scope` (`ws_rpm`, `rt_route`), `key` (a workspace id, a route
  name or a keyed credential digest), `window_start` (epoch seconds, a multiple of 60), `replica_id`, `workspace_id`,
  `value`, `updated_at`. Swept 10 minutes after the window.
- `cc_counter_gauges`: `scope` (`ws_streams`, `guard_subagents`), `key`, `replica_id`, `workspace_id`, `value`,
  `updated_at`. A replica's rows go when it drains, and are swept an hour after its last heartbeat.
- `cc_single_use`: `kind` (`nonce` or `hop`), `value_digest` (16 bytes of a BLAKE3 hash keyed with the single-use key;
  the nonce or hop marker itself is never stored), `expires_at` (the value's lifetime plus 30 s). Swept every 30 s.
- `cc_dataplane_replica_state`: one row per replica: `replica_id`, `kind`, `snapshot_versions` (kind to version
  number), `last_sync_at`, `sync_lag_ms`, `sync_errors`, `key_fps` (8-hex fingerprints of the checkpoint, vault,
  single-use and token-secret keys: they tell whether two replicas hold the same key and reveal nothing of it), `ready`,
  `updated_at`. Shown in Account > Data plane. Swept a day after its last update.
- `cc_workspace_quotas`: `workspace_id`, `rpm`, `streams`, `updated_at`, `updated_by` (the workspace's request-rate and
  concurrent-stream limits).
- `cc_dataplane_replicas` (listed above) is read by Account > Data plane; its `auth_epoch` and `heartbeat_at` are the
  replica's view of the last access change and its liveness.

**Telemetry and audit:** `cc_telemetry`, `cc_audit_log`, `cc_advisor_actions`, `cc_turn_repairs`,
`cc_turn_repair_meta`, `cc_dataset_runs` (`results`/`aggregate` are score/pass-fail summaries over the rows in
`cc_dataset_rows`, not the rows themselves), `cc_datasets`.

## Unwired: in the schema, nothing writes them yet

These tables and columns exist (so a fresh install has the table, and old references to it in code still work),
but no production code path inserts into them, so a real deployment never has rows there to worry about:

- `cc_guardrail_events` (`detail` included) — `runs.py`: "nothing writes them yet"; `emit_guardrail` is unwired.
- `cc_breakpoint_events` (`trigger_detail` included) — no write site anywhere in `python/context_compiler` or
  `demo/`.
- `cc_ask_first_events` (`questions` included) — `PromptStore.record_ask_first` exists and is exercised by tests,
  but nothing in the proxy or dashboard calls it; a real install never populates this table today.

If any of these three are wired up in a later release, re-check this entry: the schema already allows content
(`trigger_detail`, `questions` are free-form JSONB), so the classification will need re-doing against whatever
calls the writer first.

## How to re-run this check

Against any `CC_TEST_POSTGRES_DSN` (never a real database; the name below is never `ccdb`):

```bash
python -c "
import psycopg
from context_compiler.metrics.postgres import SCHEMA_SQL
from context_compiler import catalog_store
dsn = 'CC_TEST_POSTGRES_DSN_HERE'
with psycopg.connect(dsn, autocommit=True) as conn:
    conn.execute('CREATE DATABASE cc_datamap_check')
try:
    with psycopg.connect(dsn.rsplit('/', 1)[0] + '/cc_datamap_check') as conn:
        conn.execute(SCHEMA_SQL)
        catalog_store.ensure_schema(conn)
        conn.commit()
        rows = conn.execute(\"select table_name from information_schema.tables where table_schema='public' order by 1\").fetchall()
        print(len(rows), 'tables')
finally:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute('DROP DATABASE IF EXISTS cc_datamap_check WITH (FORCE)')
"
```

(97 tables, re-counted 2026-10-24 with the snippet above. Includes the three compile checkpoint tables (`cc_checkpoint_conversations`, `cc_checkpoint_pins`, `cc_checkpoint_seen`), the six embedded SDK tables (`cc_workspace_runtime`, `cc_runtime_hosts`, `cc_budget_leases`, `cc_runtime_charges`, `cc_runtime_batches`, `cc_runtime_meta`), the MCP gateway tables (`cc_mcp_servers`, `cc_mcp_snapshots`, `cc_mcp_sessions`) and the six Portkey/LiteLLM gateway tables (`cc_gateways`, `cc_gateway_workspace_keys`, `cc_gateway_keys`, `cc_request_gateways`, `cc_gateway_costs`, `cc_gateway_reconciliations`)). The A2A gateway adds six more, not yet re-counted: `cc_a2a_agents`, `cc_a2a_cards`, `cc_a2a_tasks`, `cc_a2a_contexts`, `cc_a2a_tickets`, `cc_a2a_push_configs`.)

Then grep each table name for its write site (`grep -rn "INSERT INTO <table>"`) and read the values passed in,
the same way every row above was checked.

## Metric definitions (what a dashboard figure counts), corrected 2026-11-06

From the data-correctness audit (`docs/handoff/data-audit/report.md` on branch `audit-data`). A figure says what it counts; where only a lifetime figure exists it says so.

New table (content-free: counts and dollars per hour): `cc_trace_rollup_facts` (hour, sent, warned, blocked, errors, comp_tokens, comp_usd), one row per hour of the trace rollup, written with the other `cc_trace_rollup_*` tables and dropped with the raw rows. After upgrading, hours rolled earlier hold no facts: run `rollup.reroll(conn, since)` (see its docstring) once; until then the Overview reads the same facts from the trace steps directly.

| Figure | Counts | Source | Not |
|---|---|---|---|
| Overview sent requests, Safety (warned / blocked / errors), compression tokens and dollars | requests whose first trace step is in the window, per request (`rollup.facts_sql`; same rules as `runs.run_delta`: a request the guard blocked was never sent, guard and observe stages are not safety warnings) | `cc_trace_steps` (rollup: `cc_trace_rollup_facts`) | the `cc_runs` counters, which are the lifetime of every run active in the window (+41% compression, +66% warned, +50% sent at 24 h). If the steps cannot be read the tiles fall back to those counters and say `lifetime of runs active in this window` |
| Safety label | pipeline warnings, not Guard firings (Guard reads `cc_rule_firings` and the older `cc_guard_events`) | | |
| Cost page compression dollars | per-request `compression_usd_saved` of the window, by root run workspace (`cost_store.compression_savings`); falls back to the lifetime counters when the window has no traced compression (`compression_scope` says which) | | |
| Overview Observability `ok_pct` | traced requests with no pipeline-stage error | | provider success (Reliability page) |
| Topology / stage dollars | `usd_saved` of APPLIED steps only (a shadow-mode step saved nothing) | `STAGE_STATS_SQL`, rollup `stage.usd` (ROLLUP_REV 2) | |
| Global Lineage | summary over every packet of the last 24 h (`cc_telemetry`); the node list is the newest 200 and the response says `truncated`, `total` | | |
| Guard dollars on scoped pages | `usd` of a guard event is a predicted loss (cache loss) or the threshold it crossed, labelled per kind (`usd_label`), never summed into one headline; counts read the same alias view as the global Guard page | `guard_store._alias` | spend |
| Budget page | tokens sent to models in 24 h, by source (a flow, no window percentage); a span is measured against its own model's window (`cost_tracker.context_window`, unknown model: no percentage) | `cc_telemetry` | a share of 128,000 |
| Cache misses | `predicted`: the guard's `cc_cache_misses` rows; `observed`: the same request's `cc_llm_usage` row read 0 cached tokens; `still_hit`: it read some. The page offers ranges only up to the first row | | predictions as misses |
| Plan snapshots | `cc_plan_snapshots`: one row per plan tool call (TodoWrite, ExitPlanMode, update_plan): item counts by status and a status code per position (0 pending, 1 in_progress, 2 completed, 3 other). Not content: counts and fixed status codes only, no title, step or plan text | `plan_record.record` (wired in Task 17), shape from `cc_rules::plan_shape` | any text of the plan |
| Embedded `agent` record | `kind: agent` on the embedded upload: `run_id`, `parent_run_id`, `subagent_type` (a plain label), `plan` (four counts: pending, in_progress, completed, other), `replans`, `spawns`, `depth`, `tool_errors`, `retries`, `turns`, `planned`. No text of any kind; the check refuses any other key (a todo title cannot ride in `plan`) | `cc-embed` `AgentBook`, ingest `agent` handler (`runtime_api.py`): parent link, type, turns and failed results go to `cc_runs`, the plan tally to one `cc_plan_snapshots` row per change | any text of the plan, the prompt or a tool |
| Embedded `prompt_score` record | `kind: prompt_score`: `run_id`, `turn_seq`, a dimension label (`cost_cache` or `compressibility`; a `clarity` score is refused: it is an LLM judge's and nothing embedded produces it) and a number 0..100 | `cc_prompt_usage` (an `emb_` + 12-hex id of run and turn, kind `user`; never equal to a proxy content hash) and `cc_prompt_scores` (judge `rules`, written on the system connection because the table is shared by hash); no `cc_prompt_versions` row | the prompt, a finding or a hash of the text |
| Plan text capture (opt-in, proxy only) | `cc_privacy_settings.capture_plan_text` / `allow_plan_text_capture`; the guarded item titles as a `cc_content` row (`source_type = 'plan_text'`, `packet_id` = the plan tool span id), off by default | `plan_text_capture.py`, shown only to a principal with the `content` permission | anything when the setting is off, the floor forbids it or content storage is off |
| Evaluation score | a word-overlap heuristic estimate (CBE), not a measured failure; drift alerts honour the selected range | `cc_cbe_evaluations`, `cc_quality_alerts` | |
| Overview top runs | ordered by the recomputed cost that is shown (stored `cc_runs.cost_usd` is a write-time cache) | `cc_llm_usage` | |
| Dollar totals | priced with today's price table; history moves if prices change | | |
| Heatmap cost | the run's lifetime cost placed in the bucket of its start | | |
| Silent caps | by-agent top 10, tool-by-name 200, heatmap top 40 rows and Runs 500 now print `showing top N` | | |
| Reach | `N of M requests`: records cover N of the window's M LLM calls | | |

Missing usage rows: a request with an applied `usage_record` trace step but no `cc_llm_usage` row had its insert fail (the proxy counts these in `/__cc_status.usage_insert_failures`). `scripts/backfill_missing_usage.py` rebuilds them from the trace step (dry run by default, `--apply --since ISO` to write). Latency and request byte sizes are not on the trace and stay empty.

## Client filter (`clients=a,b`) and `GET /api/clients`, 2026-11-07

No schema change and no new column: the filter joins `cc_llm_usage.run_id` to `cc_runs.client` (`idx_llm_usage_run`).

| Figure | Counts | Source | Not |
|---|---|---|---|
| `GET /api/clients` `runs` | runs started in the window (`hours` 1..720 or `days` 1..30, default 24 h), inside the caller's run set | `cc_runs` | |
| `GET /api/clients` `calls` | the same rows the filtered `/api/llm-usage` counts as `requests`: calls created in the window (also of runs that started earlier), relays left out | `cc_llm_usage` | calls of runs started in the window only |
| `(unknown)` (client `''`) | runs with client `''`, calls with no run, and orphan calls (a run id with no `cc_runs` row) | | shared-mode workspace view: calls with no run and orphan calls (Decision 24); `scope=org` counts them |
| `clients=` on `/api/llm-usage`, `/api/llm-usage/calls`, `/api/time-use/daily` | only those clients' rows, intersected with the window, span, `run`/`runs`/`session` and the caller's run set; absent or blank = unfiltered, identical response; names match exactly (case-sensitive; `(Unknown)` is a literal name); a name never seen gives an empty result | | |
| `/api/runs/{id}/time-use` `client`, `client_label` | the root run's `cc_runs.client` and its label | | |
| Shared mode: `/api/llm-usage` (window and `span_id`), `/api/llm-usage/calls`, `/api/llm-usage/cache-health`, `/api/ask-first` (Decision 24) | only the rows whose run belongs to the caller's workspace run set (a root run of the set or its subagents), like `/api/time-use/daily`; the per-model speed sample (`speed_basis`, `speed_samples`, thinking estimates) uses only that run set's timed calls; the cache key names the workspace and namespaces | `cc_llm_usage.run_id`, `cc_ask_first_events.run_id`, `RUN_SET_SQL` | calls with no run, orphan calls, grandchild runs (no `split.unattributed` in the workspace view); `scope=org` (org-wide readers only, else 403): every row, as in local mode |
