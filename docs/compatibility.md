# Compatibility

What each release runs on. `verified`: a test or a run on a named machine shows it; `claimed`: expected to work, not
checked. Updated with every release (programme section 13).

| Component | Versions | Status | Evidence |
|---|---|---|---|
| Python | 3.12 | verified | full suite on Windows 11, Python 3.12 (planning machine) |
| Python | 3.9-3.11 | claimed | `requires-python = ">=3.9"`; no CI run yet |
| Rust | 1.89 (declared minimum), 1.97 (CI pin), 1.98 | verified (1.97 in CI, 1.98 locally); 1.89 claimed | `cargo test --workspace`; 1.89 is the highest `rust-version` a locked package declares (uuid 1.28, `cc-checkpoint`), no build on 1.89 itself is run |
| Node | 20 | verified | `npm test` in `dashboard/` and `sdk/nodejs/` |
| PostgreSQL | 16 | verified | scratch-database tests (`python/tests/_scratch_pg.py`) on `postgres:16-alpine` |
| PostgreSQL | 13-15 | claimed | additive DDL only; no `MERGE`, no 16-only syntax |
| Browsers | Chromium (Playwright) | verified | `pytest -m browser` |
| Browsers | Firefox, Safari | claimed | |
| Providers | Anthropic Messages | verified | proxy tests over a fake upstream |
| Providers | OpenAI Chat Completions, Responses | claimed | forwarded unchanged; usage parsed |
| OpenAI Python SDK | 3.37.0 | verified | pinned in `python/tests/requirements-openai.txt`; `test_openai_stream_guard.py`, `test_responses_stream_guard.py` (RM1 on the real SDK) in a clean venv on 3.37.0; 2.54.0: claimed (the same files passed on a global Python with it, not re-run in a clean venv) |
| OS | Windows 11 | verified | planning machine |
| OS | Linux, macOS | claimed | |

## Request bytes, headers and telemetry field set (the compatibility contract)

What a proxy that changes nothing in a request must send upstream, and what a usage record carries. Each line is
pinned by the named test; a baseline proxy is the `proxy/cc_proxy.py` of the commit named in that test.

- **Request body.** When no step edits a request (no tool filter change, no compression, no guard rewrite) the proxy
  forwards the client's own bytes, whitespace included; it does not re-serialise. A baseline proxy re-serialised an
  Anthropic body compactly (`separators=(",", ":")`) even when nothing changed, so a comparison with a baseline is made
  on the parsed JSON (`proxy_session.modulo_json_whitespace`), and the current side is also checked to be exactly the
  client's bytes (`proxy_session.is_client_serialisation`). The accepted deltas stay: the compiler's trailing newline on
  an OpenAI user string, and `stream_options.include_usage` added to a chat stream.
  Pinned by `test_proxy_workspace_tokens.py::test_local_mode_without_a_token_forwards_byte_identical_headers_and_the_same_run_id`,
  `test_proxy_a2a_gateway.py::test_local_mode_llm_traffic_is_byte_identical`,
  `test_proxy_mcp_gateway.py::test_local_mode_llm_traffic_is_byte_identical`,
  `test_proxy_gateway_outbound.py::test_local_mode_builds_nothing_and_is_byte_identical`.
- **Request headers.** Every client header is forwarded, in the client's order, except the AQ scope headers
  (`x-cc-project`, `x-cc-conversation`: read by the proxy, never forwarded), `Transfer-Encoding`, and the three it
  rewrites: `Host` and `Content-Length` are set by the proxy and placed at the end, and `Accept-Encoding` is
  `identity` (in the client's place when it sent one, at the end otherwise). `x-api-key` is added from configuration
  only when the client sent no credential. `Content-Length` always equals the length of the body sent, so it moves
  exactly when the body does (it is compared as `len(body)`, not against a baseline's value).
- **Level-independent JSON.** The `json_toon` step turns a JSON tool result into TOON at every compression level and is
  stateless, so a JSON tool result is the same bytes with or without a compile checkpoint. What the checkpoint
  preserves is the compiler's level-dependent rewrite (assistant prose at O2, untouched at O0); the restart tests use
  that, not JSON results (`test_proxy_checkpoint.py`, both the restored and the lost-without-checkpoint case).
- **Usage-record detail field set** (a skipped usage record, the smallest): `pieces_new`, `pieces_resent`,
  `compression_tokens_saved`, `compression_tokens_added`, `compression_usd_saved`, `compression_scope` (a per-request
  scope record, added with 5dcd0dab; the others are older). Pinned by
  `test_proxy_trace.py::test_history_counts_ride_on_a_skipped_usage_record`. A new member needs this line and that test
  changed together.

## Database schema

Every schema change is additive (`CREATE ... IF NOT EXISTS`, seeds `ON CONFLICT DO NOTHING`); applying a release's
schema twice changes nothing. Release by release:

| Release | Adds |
|---|---|
| 0.2.0-alpha.1 | (no schema change) |
| C3 R1 | `cc_catalog_meta`, `cc_organizations`, `cc_catalogs`, `cc_namespaces`, `cc_assets`, `cc_catalog_grants`, `cc_run_namespaces`, `cc_namespace_budgets`; no existing table altered |
| C3 R2 slice 1 | `cc_principals`, `cc_group_members`, `cc_workspaces`, `cc_workspace_members`, `cc_workspace_bindings`, `cc_workspace_tokens`, `cc_run_workspaces`, `cc_org_settings`, `cc_auth_meta`, `cc_dataplane_replicas`, `cc_auth_events`, `cc_schema_migrations`; the one-time `Default` workspace migration; no existing table altered (`test_workspace_store_pg.py::test_the_r2_block_has_no_alter_and_applying_twice_changes_nothing`) |
| C3 R2 slice 2 | `cc_tool_policy`, `cc_tool_access_decisions`, `cc_tool_access_minutes`; no existing table altered (`test_tool_access_store_pg.py::test_the_slice2_block_has_no_alter_and_applying_twice_changes_nothing`, `::test_existing_tables_are_not_altered`) |
| C3 R2 slice 3 | (no schema change) |
| C3 R2 slice 4 | `cc_workspace_budgets` (one budget per workspace: `limit_usd`, `warn_pct`, `enforce`, `period`), `cc_cost_settings` (`cost_rules_fail`, seeded `open` for `org_default`), `cc_budget_ledger` (per workspace, `YYYY-MM` period and replica: `usd_micros`, `requests`; index on `period`), `cc_budget_events` (per-minute budget outcome counts), `cc_guard_event_workspaces` (a guard event's workspace by `request_id`, so a runless OpenAI-path budget event shows in its workspace's Guard view); `cc_budget_ledger` (at least 400 days), `cc_budget_events` and `cc_guard_event_workspaces` join the retention list; no existing table altered (`test_cost_store_pg.py::test_the_slice4_block_has_no_alter_and_applying_twice_changes_nothing`, `::test_existing_tables_are_not_altered`) |
| C3 v3 scopes part 1 | `cc_projects`, `cc_project_members`, `cc_project_bindings`, `cc_run_projects` (a run's project and conversation ids); no existing table altered |
| C3 R3 identity | `cc_idp_settings` (seeded for `org_default`), `cc_group_mappings`, `cc_org_role_mappings`, `cc_scim_tokens`, `cc_idp_user_attrs`, `cc_service_credentials`, `cc_device_codes`, `cc_break_glass`, `cc_sso_accounts`; no existing table altered |
| C3 R3 gateways | `cc_gateways` (registered Portkey / LiteLLM gateways: URLs, modes, credential references), `cc_gateway_workspace_keys` (a workspace's managed key references), `cc_gateway_keys` (links a `gateway_key` token to its gateway), `cc_request_gateways` (per-request gateway ids, correlation, provisional cost, relay marker), `cc_gateway_costs` (allow-listed gateway log rows), `cc_gateway_reconciliations` (runs and verdicts); `cc_gateway_workspace_keys` joins the direct RLS tables and the other five the org-scoped ones; `cc_request_gateways`, `cc_gateway_costs` and `cc_gateway_reconciliations` are kept exactly 90 days; `cc_workspace_tokens.kind` gains `gateway_key` and `cc_auth_events.outcome` gains the gateway refusals (values, not columns); a partial unique index allows one outbound gateway per install; no existing table altered |
| C3 R3 embedded SDK | `cc_workspace_runtime` (a workspace's placement, bundle lifetime and largest lease), `cc_runtime_hosts` (embedded host ids, principal, SDK language and version, counts), `cc_budget_leases`, `cc_runtime_charges` (the once-per-request charge key), `cc_runtime_batches` (upload idempotency keys, 7 days), `cc_runtime_meta` (digests of settings kept outside the database); the first four are workspace-scoped RLS tables and the batches follow their host; no existing table altered |
| C3 R3 MCP gateway | `cc_mcp_servers` (gateway rows: endpoint, credential reference, probe interval, status, approved digest), `cc_mcp_snapshots` (observed definitions by digest), `cc_mcp_sessions` (hashed gateway sessions); `cc_mcp_sessions` joins the direct RLS tables and the other two the org-scoped ones; `cc_tool_access_decisions` gains the phases `mcp_list` and `mcp_call` (values, not columns); no existing table altered |
| C3 R3 cache recovery | `cc_checkpoint_conversations`, `cc_checkpoint_pins`, `cc_checkpoint_seen` (shared-mode compile checkpoint: keyed digests, levels, ids; no content). Their foreign keys to `cc_workspaces` and between them (`ON DELETE CASCADE`) are added by `catalog_store.ensure_schema`, each only while missing; no existing table altered; no RLS policy yet |
| Proxy hardening | `cc_llm_usage` gains nullable `completion VARCHAR(16)`, `termination VARCHAR(32)` (`terminal_event`, `missing_finish_reason`, `eof`, ...), `usage_basis VARCHAR(16)` (`ADD COLUMN IF NOT EXISTS`, no default; NULL on older rows; mirrored by the dashboard's `_ensure_llm_usage_columns`); no other table altered (`test_llm_usage_postgres.py::test_completion_columns_nullable_additive`) |
| Time analytics | `cc_llm_usage.thinking_ms`, `answer_ms`, `tool_request_ms` (INTEGER) and `output_timing_basis` (VARCHAR(16)): additive, nullable, no default; NULL on older rows; existing inserts and readers unchanged (`test_llm_usage_postgres.py::test_timing_columns_nullable_additive`) |
| Tool command recording | `cc_spans.command_head` (nullable `VARCHAR(255)`, guarded `ADD COLUMN IF NOT EXISTS`: a shell tool span's allow-listed command head, e.g. `cargo test`, never an argument; NULL on other spans and older rows); applying twice changes nothing (`test_tool_command_head.py::test_applying_the_migration_twice_changes_nothing`) |
| Opt-in command capture | `cc_privacy_settings.capture_tool_commands` and `.allow_tool_command_capture` (nullable `BOOLEAN`, guarded `ADD COLUMN IF NOT EXISTS`; NULL = off / allowed). A row made only for these flags has `mode = ''`, which every mode reader skips. Captured text is a `cc_content` row (`source_type = 'tool_command'`, `packet_id` = the tool span id): no new table. Applying twice changes nothing (`test_tool_command_capture.py::test_the_settings_reader_reads_the_table`) |
| Opt-in plan text capture | `cc_privacy_settings.capture_plan_text` and `.allow_plan_text_capture` (nullable `BOOLEAN`, guarded `ADD COLUMN IF NOT EXISTS`; NULL = off / allowed). A row made only for these flags has `mode = ''`. Captured titles are a `cc_content` row (`source_type = 'plan_text'`, `packet_id` = the plan tool span id): no new table. The `cc_plan_snapshots` structure rows are unchanged and written regardless |
| Plan structure and embedded agent records | `cc_plan_snapshots` (counts and status codes per plan tool call; additive table). The embedded `agent` and `prompt_score` upload kinds (additive: an older control plane refuses them as `unknown_kind`, and an older SDK never sends them). No existing table or column altered. Plan metrics start at the Task 17 proxy deploy or the embedded SDK release that carries these records; older runs read "plan not recorded" |

## Embedded run client

An embedded run's `cc_runs.client` comes from the wrapping adapter's id (`anthropic`, `openai`, `bedrock`, ...) or a
`client=` runtime argument (which wins), validated in Rust (`cc_policy::clients::client_label`: lowercase
`[a-z0-9_.:-]`, 1-32 bytes; anything else is empty, never a refusal). No upload field is added: the core sends the
client on a `run_begin` record (its `client` field existed already) ahead of the call's `usage`, so an older control
plane accepts the batch unchanged (`cc-embed` `client_run_begin_is_accepted_by_the_existing_ingest_schema`). A run whose
first call was uploaded by an older SDK keeps its empty client. An older core without `set_client` records no client. Only `usage` rows count toward the 50,000-row `records_backpressure` limit;
a `run_begin` row waits beside its usage and is never dropped. Verified at runtime in Python and Node
(`sdk/nodejs/test/embedded-client.test.js` against a freshly built cc-node addon).

## Stale-result truncation (`CC_STALE_TRUNCATE`)

Off by default and additive: no schema change unless it is turned on (`cc_stale_truncate_month`, created by
`schema.sql`, one row per workspace and UTC month). With it off the request bytes are identical to before. Trace
component `stale_truncate` is new (the telemetry `cc.component` enum gained it). Anthropic Messages requests only. The
native extension must be rebuilt (`_core.StaleTruncator`, `CacheGuard.stale_signal`).

## Client filter (`clients=`) and `GET /api/clients`

Additive, no schema change. `/api/llm-usage`, `/api/llm-usage/calls` and `/api/time-use/daily` accept `clients=a,b`
(at most 16 names of 32 characters; control and invisible format characters are refused with 422); without it each
response is exactly as before. New `GET /api/clients` (read role). `/api/runs/{id}/time-use` gains `client` and
`client_label`. Needs the rebuilt native extension (`_core.parse_clients`, `_core.client_rows`): with an older one the
default reads are unchanged, a given `clients=` and `GET /api/clients` answer 503 "client filter unavailable", and
`client_label` is null.

## Spend endpoints follow the workspace run set in shared mode (Decision 24)

Behaviour change in shared mode only; no response shape change. `/api/llm-usage`, `/api/llm-usage/calls`,
`/api/llm-usage/cache-health` and `/api/ask-first` were org-wide (scope class ORG: an org admin saw the whole
organisation's cost, tokens, models, cache savings and model speeds, everyone else got 403 `org_wide_view`). They are now
WORKSPACE routes: every caller with read on the workspace gets 200 with only the figures of their workspace's run set
(`X-CC-Workspace`, default `ws_default`), and an org admin who used to see organisation totals now sees the selected
workspace's. Calls with no run are left out (no `split.unattributed`). The per-model speed sample is the run set's own.
Local (single-user) mode is unchanged: every row.
Workspace readers who used to get 403 now get 200: read on a workspace already shows that workspace's spend through
Overview and `/api/time-use/daily`. The org-wide view is explicit: `scope=org` on the four reads, only for an org-wide
reader (otherwise 403 `org_wide_view`); it keeps `split.unattributed` and the org-wide speed sample. Any other `scope`
value is 400. In the workspace view, ask-first events with no run, orphan calls (a run id with no `cc_runs` row) and
grandchild runs are left out (the family is a root and its direct children, as on Overview); `split.unattributed` is
absent (no frontend reader). The frontend does not send `scope=org` yet: FinSecOps shows the selected workspace.
`scope=org` with `run=`/`runs=`/`session=` still looks the runs up in the caller's selected workspace: a foreign run
is 404. `/api/clients` counts the same way: in the workspace view the `(unknown)` chip no longer counts calls with no
run or orphan calls; `scope=org` gives the org counts. Org-wide GET reads are not audited (pre-existing; a separate task).
