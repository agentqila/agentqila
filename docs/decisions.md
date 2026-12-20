# Proxy hardening decisions

These are the decisions of the proxy-hardening plan (`docs/superpowers/plans/2026-11-07-proxy-hardening.md`), as
they were built. The limits and their environment variables are in `docs/configuration.md`.

| Id | Decision | Where it lives |
|---|---|---|
| D1 | The proxy identifies the caller from the path and headers before it reads the request body. A request refused before its body is read gets `Connection: close`, and the proxy drains a bounded amount of the body (64 KiB within 0.5 s) and then half-closes. A Windows client then reads the answer instead of getting a reset. | `_do_post`, `context_compiler/ingress.py` `drain` |
| D2 | Completion, deadline, outbox format and the error map are in the new crate `cc-proxy-core`, bound in `cc-python`. It is one shipped package. | `crates/cc-proxy-core` |
| D3 | Socket timeouts, closing the upstream, detecting a client disconnect and the outbox file I/O stay in Python, because they act on `http.server` and `http.client` objects. Rust decides the waits and the order. | `ingress.py`, `upstream_deadline.py`, `outbox.py` |
| D4 | The defaults are: max body 32 MiB, body read 30 s, 256 requests in flight, upstream connect 10 s, response headers 600 s (raised from 120 s by the Task 5 review, because non-streamed extended-thinking calls send headers late), stream idle 300 s, overall 3600 s. | `docs/configuration.md` |
| D5 | Stream completion is one of `complete`, `incomplete`, `failed`, `blocked` or `client_gone`, plus a termination reason. Every SSE event feeds the Rust tracker. The first terminal-class event decides. An upstream reset before the terminal event is `eof`, and a policy abort is `blocked/policy_block`. | `StreamObserver._handle_event`, `_end_completion` |
| D6 | The client (SDK) owns retries. The proxy never retries a generation, and every scenario checks for exactly one upstream attempt. | sandbox `one_attempt` |
| D7 | Mandatory records are usage rows and the proxy's decision rows: guard warnings and blocks (`cc_guard_events` and their workspace link), guardrail firings and breakpoint events. A connection failure puts them in the outbox (decision rows as `audit` records) and they are replayed with the same insert. Usage rows are exactly-once (`idem_key`). Decision rows are at-least-once: their tables have no idempotency key, so a crash between the commit and the acknowledgement can write one twice. The dashboard's admin audit is written by the dashboard, not the proxy, so it is outside the proxy outbox. Optional records (spans, telemetry, run deltas, traces) are dropped and counted. | `outbox.py`, `metrics/postgres.py` `MANDATORY_BATCH_KINDS`, `/__cc_status.recording.backlog_by_kind` |
| D8 | The outbox is an append-only file with one line per state change. The last line for a key wins, and `ack`/`quarantined` tombstones end a key. Compaction happens on open. Keys are at most 80 bytes. Usage rows are inserted with `ON CONFLICT DO NOTHING` on `idem_key`. Connection failures retry forever; the 5th data failure quarantines the record. | `cc_proxy_core::outbox`, `outbox.py`, `cc_llm_usage.idem_key` |
| D9 | Public errors have the body `{"error":{"type":"proxy_error","code","message","request_id"}}` and the header `x-cc-request-id`. There are eight fixed codes. Exception detail goes only to the proxy log, as `proxy_error <id> <kind> <repr>`. | `_send_public_error`, `_send_error`, `upstream_deadline.public_kind` |
| D10 | `usage_basis` is one of `measured`, `partial`, `estimated` or `missing`. An incomplete stream keeps a row: partial usage when some was seen, otherwise the proxy's estimate (`estimated`). | `_record_llm_usage`, `StreamObserver.interrupted` |
| D11 | Hardening shares one stream-observer hook with time analytics. | `StreamObserver` |
| D12 | The UI goes on a Safety > Operations tab (Task 15). | dashboard |
| D13 | Trace-level completion is `cc_llm_usage.completion`. | schema |
| D14 | A tracked stream succeeds only when it is `complete`. Revised by the deep review on 2026-11-08: the tracker runs only for a real `text/event-stream` body. With no tracker (an old core, or a provider that ignored `stream: true` and answered JSON), completion is NULL (unknown) and success follows the HTTP status, so the live success view never reads 100 % failed. Deploy the core together with the proxy anyway. | `_relay_stream`, `StreamObserver(track_completion=...)` |

## 2026-11-11: encrypted workflow revisions

The workflow repository stores immutable canonical snapshots and version-specific authenticated review in the application, not Git. Prompt/response/context/event payloads are always envelope-encrypted before PostgreSQL; metadata-only remains the default. Use the existing native envelope/KMS interface directly because the general privacy helper tokenizes text and would change the snapshot digest. Known secrets are removed explicitly before canonicalization; other text round-trips under encryption. Cost if wrong: disclosure or a false reproduction claim. AAD and workspace-keyed integrity checks, real database canaries, separate tenant grants and strict audit protect the new boundary. Local execution can fetch approved versions in memory and upload encrypted, pinned transcripts; arbitrary orchestration and certified production provenance remain out of scope. Cost if misrepresented: side effects or false causal evidence. Stable version keys and retained wrapping keys are operational prerequisites; a workflow rewrap job is not yet implemented. Integration details and all limits are in `docs/handoff/workflow-versioning/README.md`.

## 2026-11-10: workbench controlled investigation adapter

The first investigation slice is a local, explicit-content CLI with Rust case validation, workspace-keyed config snapshots, distinct-name reviewer attestations, a single preserve-unit intervention, fixture-only tools and existing Rust reference scoring. This implements a bounded controlled experiment without inventing the missing shared ProtectionContext gate. Cost if wrong: command-line adoption is slower; the crate and host can later sit behind the authorized service. Attestations are not authenticated approval, supplied source IDs are not observed provenance, and repeated trials of one case never authorize promotion. Cost if those distinctions are lost: unauthorized capture and overfit releases. Reports mark their evidence sources and always refuse promotion. Pricing is operator-supplied, so reservations are estimates, not provider billing guarantees. Details and the remaining ledger: `docs/handoff/workbench-investigations/README.md`.

## 2026-11-10: paging and DataTable hardening (branch harden-paging-table)

| ID | Decision | Where |
|---|---|---|
| H1 | With `offset` (paginate=true) `query_runs` no longer re-sorts the page by the recomputed cost: the SQL order (stored `cost_usd`, then `started_at`, then `r.run_id DESC`) is kept, so a run never moves between pages because of the recompute. Callers without `offset` keep the old three-times-read plus Python re-sort. | `_DashboardDB.query_runs` |
| H2 | The pagination note and the Runs page text say cost order uses the stored estimate while shown costs are recomputed, so a cost-sorted page is not strictly ordered by the shown figure. | `list_runs`, `Runs.jsx` |
| H3 | A real-Postgres paging test (scratch database, skipped without `CC_TEST_POSTGRES_DSN`, the variable the other `*_pg.py` tests use) pages 7 runs with tied and distinct keys at limit 3 for `recent` and `cost`, and checks the namespace scope on pages. | `python/tests/test_runs_paging_pg.py` |
| H4 | `DataTable` uses only public react-router APIs: `useInRouterContext` picks a router-backed variant (`useLocation`, `useNavigate`) or a plain-state variant, both feeding one presentational core. No duplicate state: URL values in the router variant, `useState` in the plain one. The table view is `useMemo`. Copy link and saved views stay router-only, as before. | `DataTable.jsx` |


## 2026-11-10: client-profile protection (owner away; decided and recorded)

Plan: `docs/superpowers/plans/2026-11-10-client-profile-protection.md`. Ruling it builds on (2026-11-09): settings apply install floor > organization > workspace > client profile, strictest wins; groups carry permissions only; keys are never typed in a screen.

| Id | Decision | Where it lives |
|---|---|---|
| P1 | A client profile gets an optional `protection` object (`privacy_mode`, `content_storage`, `debug_logs`; null or absent = inherit). Closed value lists; an unknown key inside it is refused with the same codes as the rest of the profile (`unknown_field`, `control_disable_attempt`, `secret_in_profile`); a bad value is `bad_protection`. The whole file is refused on any issue. | `cc-policy::clients` |
| P2 | The existing booleans `content_storage` / `debug_logs` stay. `false` and `protection.<field>: "off"` mean the same, and the stricter of the two applies. The unknown-client default (stores nothing) is therefore also a protection level. | `ClientProfile::protection_levels` |
| P3 | The empty `protection` object is not serialised, so the digest of a table that does not use it is unchanged (no "proxy differs from dashboard" noise on deploy). The levels a profile contributes (`protection_levels`) are added to the table JSON and to the resolve result, outside the digest. | `Table::to_json`, `clients_resolve` |
| P4 | The level names and value orders move into Rust (`PROTECTION_LEVELS`, `protection_order`, `resolve_protection`); the existing `protection_resolve` binding calls them and accepts the fourth level. `protection_levels()` is a new binding, so the Python level names are not duplicated. | `cc-safety::privacy`, `cc-python` |
| P5 | A value looser than a level above is accepted in the file (it is a no-op) and shown as raised, never applied. The editor offers Inherit and stricter values only, so it cannot write one; a hand-edited loosest value reads as Inherit and is dropped on the next save. | resolver, `clientsEditor.js` |
| P6 | The workspace Protection view keeps its meaning (what this workspace may choose) and gains `clients`: per profile that sets a level, the effective value and the source over all four levels. The source is `client_profile` only when the profile binds. | `protection_settings.client_results`, `GET /api/settings/protection` |
| P7 | The proxy applies content storage and debug logs through `_client_profile_limits` (an `off` from either the boolean or `protection`), still ANDed with the install and the workspace. The privacy mode floor of the matched client is a per-request context value that `privacy_mode.current_mode` combines with the workspace mode (strictest, Rust `privacy_resolve`); it is reset at the start of every request and copied into the background evaluation thread. | `proxy/cc_proxy.py`, `privacy_mode.CURRENT_CLIENT_FLOOR` |
| P8 | No database change: profiles stay in `clients.json`, so the Clients API accepts the field through the existing Rust validator, with no new route. | `clients_api.py` |
| P9 | A save that newly tightens protection asks for confirmation (ConfirmDialog) with the effect on data: Sealed and Encrypted change what the dashboard can read back, Off stops recording. Already stored content is not changed. | `ClientsEditor.jsx`, `protectionImpact` |
| P10 | Out of scope, left as is: an organization level for content storage and debug logs; code that stores or logs on threads that do not inherit the request's context (it keeps the workspace mode; listed as unverified in the release notes). | plan |


### Follow-up, 2026-11-10: privacy mode is hidden on client profiles (P10 decided)

| Id | Decision | Where it lives |
|---|---|---|
| P10 | The per-profile Protection section offers content storage and debug logs only. Privacy mode on a profile stays in the Rust schema, the resolver and the request-thread floor, but the editor does not offer it until every capture path reads `CURRENT_CLIENT_FLOOR`. A `privacy_mode` already in `clients.json` (hand-edited) is shown read-only with the note "privacy mode on a client profile is not enforced on every capture path yet; set it in Settings > Privacy", and is kept unchanged on save, never dropped. | `ClientsEditor.jsx`, `clientsEditor.js` |
| P11 | The Protection view reports `privacy_mode` of a profile with `partial: true` and a one-line `partial_reason`, so the source `client_profile` is not presented as fully enforced. | `protection_settings.PARTIAL_FIELDS` |

Capture paths found that read the workspace mode only (they do not see the profile floor, which is a context value of the request thread and the copied context of the evaluation thread):

- `python/context_compiler/runs.py:762` (run title protection, written when the trace is finalised; the trace writer thread is not given the request context)
- `python/context_compiler/plan_text_capture.py:187`
- `python/context_compiler/tool_command_capture.py:183`
- `python/context_compiler/readiness/store.py:53`
- `python/context_compiler/prompt_scoring/store.py:72` (judge thread: "no request", strictest workspace mode in force)
- `python/context_compiler/tool_decisions.py:68`

Read on the request thread and expected to see the floor, but not proven by a test: `python/context_compiler/interceptor.py:2039`, `proxy/cc_proxy.py:211`, `proxy/cc_proxy.py:2370`, `python/context_compiler/prompt_scoring/service.py:104`. The evaluation thread (`proxy/cc_proxy.py:5215`) gets the floor through a copied context. To lift the restriction: give each listed path the floor (copy the context into its thread, or pass the client's floor with the job), test it, then offer the select again.


### Follow-up, 2026-11-11: privacy mode on a client profile is enforced everywhere (P12, supersedes P10 and P11)

| Id | Decision | Where it lives |
|---|---|---|
| P12 | Every capture path reads the matched client's privacy floor. Request-thread paths (plan text, shell command, decision samples, interceptor, debug log) already did through `CURRENT_CLIENT_FLOOR` and now have tests. Off-thread paths are fixed: the trace writer passes the floor from the trace (`privacy_mode.client_floor_of(trace)` into `current_mode(..., client_floor=)`, used by `runs.run_delta`), and `PromptScoring.submit` carries the submitting request's floor into the worker job (covers `prompt_scoring/store.save_scores`, `readiness/store.record`, the readiness shadow job). Only the floor is carried, not the workspace, so a judge call keeps the strictest-anywhere mode. No Rust change: the combine stays `privacy_resolve`. The editor offers privacy mode again (Inherit, Encrypted, Sealed); the Protection view no longer reports `partial`. | `privacy_mode.py`, `runs.py`, `prompt_scoring/service.py`, `ClientsEditor.jsx`, `clientsEditor.js` |


### Workbench continuation, 2026-11-11

- Compare only a unique earlier manifest in the same workspace, run and conversation. Equal timestamps yield no data. Cost if wrong: extra no-data responses; accepting ambiguous predecessors would create misleading failure explanations.
- Record only accepted compiler pass metadata, bounded to 32 static names; preserve process/compile cache origin and candidate reversion. Keep full manifest originals off the proxy hot path. Cost if wrong: metadata overhead or missing transformations; benchmark before review, and never treat compiler receipts as the complete transformation pipeline.
- Run expiry from a clean startup-owned context, bounded to 1,000 rows per ciphertext table with SKIP LOCKED. Refuse request scope and skip read-only instances. Cost if wrong: delayed physical deletion during downtime; expiry checks still deny reads immediately.
- Owner approved durable rule-version and correlation prerequisites before M2b. Do not join policy/tool causality by timestamps or invent historical versions. Cost if wrong: more implementation work before the timeline, rather than false provenance.


### M2b exact policy and event identity, 2026-11-11

- Keep integer rule versions for compatibility and add an exact keyed revision reference. The native engine caches references with the loaded snapshot and stamps firings while holding that snapshot lock. Cost if wrong: a missing link remains visible; using the integer alone could silently explain a decision with a recreated rule.
- Encrypt canonical historical rule bodies before SQL, using the existing application envelope and KMS adapters. Install-global rule history follows the current install-global rule ownership. Cost if wrong: global configuration cannot be presented as per-workspace policy; a future multi-org rule model needs a separate ownership migration.
- History is unavailable without the stable history key. Sealed skips content history and leaves policy changes possible; otherwise configured history encryption failure aborts a configuration write. Cost if wrong: unavailable historical details or a refused edit, rather than plaintext fallback.
- Correlate by canonical server request UUID. Optional tool references bind workspace, run and original tool call ID under a separate keyed domain. Never join by timestamps; legacy opaque request IDs stay uncorrelated. Cost if wrong: incomplete timelines, rather than cross-agent or cross-tenant causal claims.


- KMS transition guard: retained encrypted workflow/report/rule-history records prevent removing the cloud key configuration, and prevent switching cloud-provider families until migration is implemented. Ownership is checked with explicit workspace/org SQL, not an ambient organization context. Existing local ccenc2 workflow envelopes remain readable after first configuring cloud KMS; an explicit org-key disable still refuses reads. Cost if wrong: conservative refusal of a provider change until retained data is migrated, rather than unrecoverable records. This guard is not an implementation of envelope rotation.

## Automatic workflow capture and versioning, 2026-11-11

Plan: `docs/superpowers/plans/2026-11-11-auto-workflow-capture.md`; slice reports next to it.

| Id | Decision | Where it lives |
|---|---|---|
| W1 | Capture is automatic, approval is not. Capture and versioning never wait for a person; approval applies only at promotion. | `workflow_store.Store.capture`, `Store.promote` |
| W2 | The version key is a keyed BLAKE3 fingerprint of the agent definition (system prompt, tools with names and schemas, model, relevant settings), canonicalised and workspace-scoped (R18). Message content is not part of it. | `cc-manifest` `workflow.rs` `fingerprint` |
| W3 | Per-profile switch `protection.workflow_capture` (`off`, `metadata`, `content`), off by default. `content` is refused under an effective Sealed mode and is always stored as envelope ciphertext. | `cc-policy` `clients.rs`, `cc-safety` `privacy.rs` |
| W4 | Off the hot path: the proxy hands a reference to the request bytes to the trace writer; no database or crypto work on the request thread. The P12 floor applies on the writer. | `workflow_capture.py`, `trace.py` |
| W5 | Retention 30 days for content, 180 days for metadata (run links and notices), admin-configurable; version rows are immutable. A per-workspace size cap stops content (not metadata) with a visible notice. | `workflow_capture.retention`, `cc_workflow_capture_notices` |
| W6 | Approval policy per workspace: `manual` (default) or `rule` = same agent, no new tools and no new MCP servers compared with the last approved version. Approvals store the principal ref or the rule id, and the version digest. | `workflow.rs` `approval_rule`, `promotion_check` |
| W7 | Agents outside the proxy are out of scope. The record keeps an `origin` field (`captured` or `supplied`) for a later ingest endpoint. | `cc_workflow_versions.origin` |

Rulings made during the build:

| Id | Ruling | Where it lives |
|---|---|---|
| W8 | A Responses request with `previous_response_id` that leaves out `instructions` or `tools` is skipped (`inherited_definition`): its definition is the server's carry-over, not the agent's. | `workflow.rs` `capture` |
| W9 | Whitespace collapsing also applies inside schema strings (`enum`, `pattern`, descriptions). A change only in internal whitespace does not make a version. | `workflow.rs` `canonical_def` |
| W10 | `max_tokens` and `max_output_tokens` are excluded from the fingerprint, because clients change them per turn. | `workflow.rs` `SETTINGS` |
| W11 | The approval rule refuses only new tools and new MCP servers. A changed schema on an existing tool, or a changed prompt, model or settings, does not block auto-approval. | `workflow.rs` `approval_rule` |
| W12 | MCP servers attached through the Anthropic `mcp_servers` request field are not detected. Claude Code `mcp__<server>__<tool>` names and Responses `mcp` tools are. | `workflow.rs` `mcp_server` |
| W13 | A person cannot approve a version they authored (same keyed actor ref). | `Store.approve` |
| W14 | Older versions without a definition record cannot be diffed (`definition_record_missing`) or auto-approved; they need a person. | `Store.definition_diff`, `approval_rule` |
| W15 | Run counts (follow-up): each run link carries content-free `counts`: message count by a fixed role set (others count as `other`), turns (runs of assistant items in the request + 1), decoded request and response bytes, and `complete`. Allowed in metadata mode. Response bytes are summed per chunk on the relay; a stream that errors, times out or loses the client is marked incomplete. | `workflow.rs` `run_counts`, `cc_workflow_run_links.counts` |
| W16 | Captured versions have no human author (actor `cc-proxy-capture`), so the self-approval check (W13) applies only to supplied versions. Approving a captured version needs `write` permission and a person's judgment: the approver should not be the person who changed the agent's prompt in their own client. Content storage and the capture level for capture resolve tighten-only over install (`CC_PROXY_STORE_CONTENT`, `CC_WORKFLOW_CAPTURE`) > workspace > client profile; content refused there falls back to metadata with the notice `capture_content_storage_off`. | `Store.approve`, `workflow_capture.effective_mode` |
| W17 | A captured run reuses any existing version of its workflow with the same definition fingerprint; a version is created only when none exists. Before hashing, only these per-request volatile system lines are dropped: a line starting `x-anthropic-billing-header`, `Today's date is YYYY-MM-DD[.]`, and lines starting `Current date:`. No other text is stripped, and the stored content snapshot keeps the text as sent. | `workflow.rs` `volatile_line`, `Store.capture` |
| W18 | Capture caps on the request thread (size check and a counter only; no parsing or crypto): request bodies above `CC_WORKFLOW_CAPTURE_MAX_BODY_BYTES` (default 2 MiB) are not captured (notice `capture_body_too_large`), and bodies held for the writer are limited to `CC_WORKFLOW_CAPTURE_QUEUE_BYTES` in total (default 32 MiB; notice `capture_queue_budget_exhausted`). The run records as usual. The budget is released when the writer reads the body or the trace is dropped. | `workflow_capture.note`, `TraceWriter` |
| W20 | (2026-11-12, owner-approved design) Unknown Responses item types: a client profile field `unknown_items` = `refuse` (default everywhere) or `scan_and_forward` (built-in default for `codex` only). Under `scan_and_forward` an unknown item is not refused: every string in it is scanned as tool-result text and the item is forwarded unchanged. This is **less strict** than `refuse`: such an item reaches the provider scanned but not governed (no rule understands it). Tool-like items (call/result keys), deeply nested or oversized items are refused in every mode, so an unknown item is never a way around the tool gate. `CC_UNKNOWN_ITEMS=refuse` forces `refuse` install-wide. Cost if wrong: an unknown item type carries meaning a rule should have read (it still had the safety scan); the opposite cost, refusing, broke Codex twice in one day. | `cc_shape::unknown_items`, `cc_policy::clients` |
| W19 | (2026-11-12, coordinator ruling on the federation/assurance integration) Importing a report into an unreviewed revision is allowed only when a **person** approved that exact version digest; a `rule` approval (automatic policy, no person) never stands in for the review, and neither approved nor reviewed is refused with `workflow_revision_review_required`. Cost if wrong: a team relying on the rule policy must still have someone review (or approve) before importing scores, a small manual step rather than scores attached with no human judgment. | `Store.experiment` |

## Rule-history content versus the content-storage floor (2026-11-11, owner delegated the decision)

Encrypted rule history (exact effective rule bodies in `cc_rule_versions`) stays governed only by Sealed mode, not by the install-level content-storage setting. Rule bodies are administrator configuration, not proxied traffic, and the history is what makes guard decisions explainable. Sealed still skips it. If an install treats rule bodies as sensitive, the follow-up is a separate switch for rule history; it is not folded into `content_storage`. Cost if wrong: an install that expects `content_storage: off` to mean "store no encrypted content anywhere" keeps encrypted rule bodies; mitigated by the encryption requirement and Sealed.

### Flight recorder, envelope lifecycle and diagnostic replay, 2026-11-11

- Preserve exact UUID/tool-reference links and report missing phases rather than guessing causality. Results supplied by clients or providers remain reported evidence. Cost if wrong: incomplete diagnostics instead of fabricated execution success.
- Allow owner-only envelope-header rewrap while SQL freezes payload bytes and revision metadata. Pin resume cursors to key epochs and retain old keys after any failed batch. Cost if wrong: a refused batch or conservative key-retirement delay, rather than lost data.
- Enforce configured MCP and outgoing agent restrictions as additional checks at dispatch boundaries. Existing catalog authorization and verified delegation remain mandatory; profile names and User-Agent never confer authority. Unsupported peer transport remains refused. Cost if wrong: a conservative denial before external I/O.
- Reconstruct supported fixture-adapter requests for recorded replay, with no network or live tools. Require distinct input digests and signed, configuration-pinned receipts for diagnostic corpus gates. Operator-supplied observations and prices cannot authorize production promotion. Cost if wrong: refused or limited diagnostic evidence rather than an unsafe production release.

- Rotation uses an explicitly inventoried owner checkout after org-admin authorization and a successful audit attempt. Queries filter organization ownership before scanning or returning cursors; tenant roles retain no UPDATE permission on immutable history. Cost if wrong: refusal under tenant permissions or an audited failed batch, rather than widening tenant write authority.

## Prompt secret scan blocks in every install mode (Task 8b, 2026-12-15, owner delegated the decision)

The brief scoped the block to hosted (shared) mode. Decided: block in local mode too. A saved prompt is resolved by
every reader and injected upstream through `X-AQ-Prompt`, and local installs are often shared or migrated later, so a
pasted key is a leak in either mode. The audited override `CC_PROMPT_SECRET_SCAN_OVERRIDE` is available in local mode
(environment or Settings). Cost if wrong: a single local user gets `secret_in_prompt` for a key they meant to keep and
turns the override on. Recorded as a Ruling in `docs/superpowers/specs/2026-12-14-confident-parity-design.md`.
