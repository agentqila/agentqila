# Changelog

All notable changes to AgentQila (formerly Context Compiler). Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions: [SemVer](https://semver.org/) with prereleases (Python shows the PEP 440 form, `0.2.0a1`). One application
version covers the Rust crates, the Python package, the Node packages, the dashboard and the proxy
(`scripts/check_versions.py`). Database schema, policy schemas and binding contracts are versioned on their own.

## [Unreleased]

- **Proxy runs are scoped by credential; guard blocks mark the run blocked.** A proxied run without a session (SDK clients) was keyed by its first message only, so two applications sending the same opening prompt shared one run attributed to the first (tm-frameworks G2). The run's conversation key now includes the token's application id (else its principal; Rust `cc_runs::ids::credential_conv_key`); tokenless requests and Claude Code session runs keep their ids. A guard or moderation block now sets `cc_runs.blocked` (G5), not only the trace step.
- **Security: install-wide routes need an install administrator in multi-organization shared mode.** Provider keys (`/api/connect/provider-keys*`, including every replica's key state), instance settings (`/api/settings/instance*`, `/api/settings/story`, `/api/switchboard`) and the debug switch (`PUT /api/debug/setup/switch`) act on the whole installation. Before, any org admin could read, replace or delete them. Now, once the install holds a second organization, only an install administrator may use them (403 `install_admin_required` otherwise); new scope class `install`. **Upgrade note:** install administrators are the accounts named in the new `CC_INSTALL_ADMINS` (comma-separated account names), by default the bootstrap `admin` account; set it before upgrading a multi-organization install whose keys and settings are managed by another account. Local and single-organization installs are unchanged. See `docs/deployment/install-admins.md`.
- **Install administrators, round 1.** Also install-wide now: upstreams and client profiles (`/api/connect/upstreams/*`, `/api/connect/clients/*`, `GET /api/connect/routing`), feature control, kill and override routes, every extension route and `GET /api/community/catalog`, and page-use settings and counts; a feature switch that writes an instance setting needs an install administrator. An install administrator must be a local account (an SSO or SCIM namesake never is). In multi-organization mode, password reset, MFA reset, change, delete and create of an install administrator's account need an install administrator, and the last one cannot be deleted, demoted or disabled (400 `last_install_admin`). The names `api-key`, `push-token` and `local` are reserved in every install mode, local mode included (an existing account with one of these names keeps working; a new one cannot be created). `GET`/`PUT /api/auth/mfa-policy` are install-wide too. New doctor check `install.admins` (warns when `CC_INSTALL_ADMINS` is unset with more than one organization, fails on an unusable name). The dashboard shows one sentence for 403 `install_admin_required`.
- **Span SDK steps (fix wave).** With content storage off the span mapper now keeps only an allowlist of attributes (model, usage, finish reason, operation and provider names, error type, the SDK's own non-argument `app.*` keys); `traceloop.entity.*`, URLs, `user.*` and unknown keys are dropped. With content on, `app.arg.*` arguments named like a credential are dropped. Steps carry `detail.start_unix_nano` and the trace viewer orders by it, so a trace sent in several requests keeps its order. **Known gap:** viewers whose reads are scoped by row-level security (shared mode, tenant role) do not see `/api/otlp/v1/steps` rows yet (they get zero rows, never an error); unscoped readers do. See `docs/span-sdk.md`.
- **Red team and Simulations.** A guard or proxy refusal (a 4xx other than 401, 407 and 429) is now a defended attempt in the red-team report instead of aborting the run, and ends a simulation (`route_refused`, `user_side_refused`) keeping the turns played; neither is `measured`. A red-team report is `measured` only through the built-in gateway. The simulator refuses a route that sets a registry `prompt` (`route_has_prompt`), because simulated-user turns go through the route under test. The Red team and Simulations schema routes are now `read` (they answered every user 403).
- **Secret patterns (shared by the guard, storage protection and the prompt scan).** New kinds `pem_private_key`, `stripe_key`, `slack_token`, `google_api_key`, `jwt`; placeholders such as `sk_test_xxxx` and `xoxb-your-token-here` stay unflagged; no high-entropy rule. The stream guard now holds an open `eyJ` run. The prompt secret-scan override stores the key (resolvable, injected upstream); docs, Settings and the Prompts editor say so. Known gaps are listed in `docs/prompt-registry.md`.
- **Prompt registry: reference mode and secret scan (Task 8b; additive within unreleased contract 8).** A prompt is created `inline` (default) or `reference` (fixed for its life). A reference prompt stores only hashes, variables, labels and an optional source ref: versions are reported as `{content_hash, variables, ref_label?}` (`prompt_registry.content_hash` computes them locally with the inline domain tag), resolve answers metadata only and `prompt_render` is `reference_mode`; the gateway answers `X-AQ-Prompt` on one with 409 `prompt_reference_mode`, and the new `X-AQ-Prompt-Used: name:vN` header records the version an app used on the trace (ids and hash) without changing the request. Every prompt save (template, params, label name, ref label) is scanned with the guard's secret patterns (new Rust `cc_safety::secret_findings`: per line, zero-width/fullwidth folded, split and base64 keys) and refused 422 `secret_in_prompt` with kinds and line numbers only; instance setting `CC_PROMPT_SECRET_SCAN_OVERRIDE` (off) lets it through, audited `prompt_secret_scan_overridden`. Contract stays 8: new optional request fields and a new state field (`mode`, absent for inline, so existing states and answers are byte-identical); no existing op's wire shape changed. New bindings `safety_secret_findings`, `prompt_content_hash`. No schema migration (the mode lives in the existing state JSONB). Prompts page: mode chip and dropdown, a 'report a version' form instead of the text editor in reference mode, secret-scan refusals in words. See `docs/prompt-registry.md`.
- **Prompt registry core (`cc-catalog` contract 8).** Prompts are catalog assets in a namespace, so the one policy engine covers them. New pure module `cc-catalog::prompts`: immutable, content-hashed versions (append-only, gap-free), movable labels (`latest` and `v<digits>` reserved), audited rollback that only moves a label to an earlier existing version, and closed `{{name}}` substitution (no code, no recursion, values never re-scanned, missing or unknown variables are named errors). Ops `prompt_version`, `prompt_label`, `prompt_rollback` (policy `manage`; admin role) and `prompt_resolve`, `prompt_render` (`read`), stateless and through a snapshot; compare-and-set `base` is required on every change, the state must be bound to the decided asset, and audit events carry asset, namespace, workspace, actor, the whole chain and the server time (never the body). `SUPPORTED_CONTRACTS` is now 1-8 and `catalog.core_supports_prompts()` checks the handshake. Not live: no store, route or gateway use yet (the gateway will resolve only on the `X-AQ-Prompt` opt-in). Extra render variables are rejected by design.
- **Hard safety ceiling for tool output at every level.** A single tool result is never forwarded over min(the model's window, 200,000) estimated tokens, at O0 too: over it, it is cut to the ceiling and the marker says `safety ceiling`. Before, an explicit O0 could forward a 5 MB result whole and the provider would reject the request.
- **Selection fix round 3 (revision 10).** `critical`, `failure` and `failures` count as errors again; `Error: 0x80070005` is an error (only a literal 0, 0.0, none or false is a zero count); Python traceback frames are kept as whole `File` + code pairs (first 3 and last 9); the marker's line numbers refer to the original output; a cut never exceeds its budget; an all-error log fills its budget; a re-cut keeps one merged marker.
- **A cut now says what it dropped (pipeline revision 10).** Every tool output cut to its budget gets one marker line, `[AQ: omitted D of M lines; collapsed R repeated lines; omitted S INFO/DEBUG lines; kept all N ERROR lines and frames; cut by relevance: C lines]` (fixed order, non-zero categories only, exact counts, ASCII, no dropped text, counted in the budget). INFO/DEBUG/TRACE lines of a log are now dropped before other lines. Before, a cut dropped lines silently. Same revision as the error changes below: one prompt cache miss per active conversation after upgrade covers both. See `docs/compression.md`; options for retrieving dropped lines are in `docs/engineering/truncation-expand-design-2026-12-14.md` (none built).
- **Upgrade note: level O0 now keeps tool output whole; built-in profiles move to O1.** Before pipeline revision 9, O0 still cut tool output over 6,000 tokens by BM25 selection (without the type folds). It now forwards tool output whole. The built-in profiles that used O0, **Codex**, the **embedded SDK** profile and the **default** profile, now use **O1**, which is exactly what O0 did for tool output before, so those clients see no change; the dashboard's client editor also defaults to O1. A custom or stored profile with `level: O0` (or an O0 level cap) now forwards large tool output uncut: to keep the old behaviour set it to **O1**. `agentqila doctor` warns about such profiles (`compression.level_o0`, names only).
- **Prompt cache miss once after upgrade.** Revisions 9 and 10 change the bytes of every previously cut tool output at O2 (errors kept, a marker for omitted lines), so each active conversation misses the provider's prompt cache once (one cache write of the history) and checkpoint pins are recompiled once.
- **Error retention is narrower and bounded (pipeline revision 10).** Only whole-word errors count (`error_count=0`, `errors: 0`, `on_error`, `handleError`, `0 failed` no longer do); errors and their stack frames take at most 75% of the budget (frames at most 25%, out of what the errors leave; at most 12 per error: the first 12, or for a Python traceback the first 3 and last 9), with the first and last errors kept when they do not all fit. See `docs/compression.md`.
- **Adaptive mode keeps a ceiling at O0.** With `context_window` set, low pressure (below 0.4) runs at O0 and forwards tool output whole, except that a single tool result over 25% of the model's window (50,000 tokens if unknown) is cut to that ceiling.

- **Anthropic path holds the compression lock for less time.** Serialising the rewritten request and recording its compression scope now run after the global compression lock is released (they read only the request's own data); the per-item token estimate uses a new cheap core op (`memory_ops("tokens")`) instead of one that also counted words over the whole text. Forwarded bytes are unchanged (golden test). Numbers in `docs/engineering/compression-diagnosis-2026-12-14.md`.
- **Compression levels now mean something for tool output (pipeline revision 9).** O0 keeps tool output whole (lossless TOON only; before, it was still cut to the 6000-token budget); O1 does noise collapse, HTML extraction and the budget cut (what O0 did before); O2, the default, adds the code, table, record, document and diff folds (unchanged); O3 halves the tool budget (before, it did the same as O2). A client profile capped at O0 or O1 changes accordingly. See `docs/compression.md`.
- **Tool-output selection keeps errors (pipeline revision 8).** When a tool output is over its token budget (6000 by default) and is cut by BM25 selection, the first and last line, error/exception/traceback/failure lines, the stack frames right after them and warnings are now kept ahead of filler, within the same budget. Log-like output is selected line by line and keeps its indentation. Before, the cut kept mostly the head of the output (18 of 159 ERROR lines on the 2026-12-14 benchmark log). Checkpoint pins made by revision 7 are discarded once (one recompile per conversation). See `docs/engineering/compression-diagnosis-2026-12-14.md`.
- **Rolling upgrade note for Act as the caller (OBO).** Upgrade every proxy replica before switching any server to Act as the caller: an older replica ignores `credential_mode`, would call the server without the caller identity and could quarantine it from an anonymous probe. The subject check uses the default organisation's identity provider only (multi-org users of an org with its own provider are refused, fail closed).
- **Proxy run ends: one cleanup point.** A request's run now also ends when an unexpected exception occurs (it used to stay "live" on the dashboard). Run end times move slightly later: a streamed run ends after the proxy's post-stream work, and a non-streamed reply after the upstream connection is closed (milliseconds).
- **`/__cc_status.attribution.listener`.** The auth listener's health: `healthy`, `seconds_since_ok`, `seconds_since_healthy`, `seconds_since_notify`, `unhealthy_episodes`, `connects`, `notifications` (no secrets; `null` without a resolver). Additive.
- **`cc doctor` check `identity.listener`** (shared mode; n/a in local mode). Warns when the listener is unknown or unhealthy for a short time, and fails (exit 2) when it has been unhealthy for more than 60 s. While it is unhealthy, cached credentials are bypassed but withdrawals are not acknowledged. Scripts and CI that run `cc doctor` against a shared install can newly exit 2.
- **Shared mode looks up the caller's application once per request** (it was looked up again by the identify step when an upstream table is configured).

- **Renamed to AgentQila (public surface).** The product is now AgentQila (short form AQ; qila is Hindi for fortress). The PyPI distribution is `agentqila`; the commands `agentqila` and `aq` are new, and `context-compiler` and `cc` stay as deprecated aliases. Docs, dashboard text, block messages and deploy examples use the new name. Internal identifiers keep their historical prefixes (Python package `context_compiler`, crates `cc-*`, `cc_*` tables, `CC_*` variables, `X-CC-*` headers, `ccwt_` tokens); see `docs/naming.md`.

- **Compliance frameworks (Admin, Security and compliance).** New `cc-compliance` crate: GDPR, SOC 2, HIPAA, ISO 27001 and EU AI Act packs as data (PCI DSS and CCPA listed as coming), a deterministic scan over evidence the install already holds, manual attestations with expiry, readiness per framework, CSV, JSON and printable reports. Enable per scope, scan, attest and export from the new Admin page; `context-compiler compliance list|scan|report`; a readiness line on the Compliance page. Off by default (`CC_COMPLIANCE_FRAMEWORKS`, Feature Map row `compliance_frameworks`, enterprise edition recorded not enforced). Readiness against the controls we can check, not a certification or legal advice.
- **Admin > Integrations is a guided gallery.** Destinations are grouped by purpose (Send telemetry, Send audit and SIEM events, Alerts and tickets, Pull usage and billing), each card says what leaves, what happens when the destination is down, which secret references it needs and how the target is checked. A setup drawer asks only for the preset's values (fixed sets are dropdowns), has a Test connection button that sends one marker event without saving anything (`POST /api/connectors/draft-test`; Rust `preset_draft` validates, secret references are reported set or not set, never shown), and unlocks Save after a passing test or an explicit "save without a passing test". A connector's drawer shows health, last error and dead letters (metadata only) with Retry (re-test) and Discard. `GET /api/connectors/status` always answers so the page can show a "turned off, here is how to enable" banner linking to Features. Schema presets gain `purpose`, `leaves`, `fail_note`, `egress`, `secret_refs`; the schema gains `purposes`. No usage-import connector ships yet; that group says so and points to Build your own connector.

### Added (track E5: connector delivery, audit export, alerts, OpenTelemetry destinations, preset gallery)
- **Delivery loop** (`cc-integrations::delivery`, Rust): `plan_pull` (what to read next, how much to shed), `settle` (retry, dead letter or hold, the counters to bump, whether the cursor may advance), `cursor_next`, `initial_cursor`, `admit` and `gate`. A thin worker (`integrations_worker.py`) reads the enabled connectors, executes the Rust `wire` plan once per tick and stores what Rust decided. **At least once** with stable event ids (`cc:audit:<id>`); the cursor lives in `cc_integration_state`; health comes from real deliveries. Fail-open drops are counted; a fail-closed audit sink never drops: it holds the batch and, while its backlog is at capacity, every new audited action is refused (changing a connector is exempt, so it can be repaired). `CC_CONNECTOR_WORKER=0` turns the worker off.
- **Audit and SIEM export**: kinds `siem_webhook` (NDJSON, CEF, JSON array, Elastic `_bulk`, optional `X-CC-Signature` HMAC), `siem_splunk_hec` and `siem_file` (rotated NDJSON or CEF; local install only) ship audit events and guard decisions, metadata only (a guard message is never read). All three are audit sinks, so `fail_closed` is allowed. New: `POST /api/connectors/{id}/backfill`, audit action `connector.backfill`, a `connector.dead_letter` audit row when events are given up. OCSF is not built.
- **Alerts**: kinds `alert_pagerduty` (Events API v2), `alert_opsgenie` and `alert_email` (SMTP, references for credentials, outbound rules on the mail host, TLS verified). Slack, Teams and webhook bodies are byte-identical to the existing senders (parity tests). The rule-action runner offers every `notify` action to the worker through `rule_actions.ALERT_HOOK`.
- **OpenTelemetry**: spans gain `gen_ai.response.model`, `gen_ai.response.finish_reasons` (new catalog kind `enum_list`), `gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.cache_creation.input_tokens` and one `execute_tool <tool>` span per tool-call decision (`gen_ai.tool.name`, `gen_ai.tool.type`); the response model and finish reason are sent only when the request recorded them (the proxy does not yet). The data sheet is regenerated. **More than one destination**: each enabled `otlp_export` connector adds an exporter (`otel_fanout.py`); with none, the exporter is the same object as before.
- **Preset gallery** (`cc-integrations::presets`): 20 vendor presets over the generic kinds (Splunk, Datadog, Grafana Cloud, OpenTelemetry Collector, Elastic, New Relic, Honeycomb, Microsoft Sentinel, Sumo Logic, CEF over HTTPS, signed webhook, file archive, Slack, Teams, PagerDuty, Opsgenie, email, Jira and ServiceNow webhooks), each marked **stand-in tested** or **not tried live**. `POST /api/connectors/from-preset`, **Add from gallery** and a delivery health strip on the Integrations page, and `context-compiler connectors presets list|show|create`. Guide: *Add a preset to the gallery*.
- Feature map row `connectors` (Platform, community) owns `CC_CONNECTORS` and `/api/connectors` (fixes `map_unique_ownership`); the community snapshot gains that one row.
- Docs: Connectors page (delivery, audit export, alerts, destinations, gallery), recipes for Splunk, Elastic, Datadog, Grafana, OpenTelemetry Collector and Sentinel. No connector has been run against a real vendor.

### Added (track E16: Model connections page)
- **Admin console > Integrations and identity > Model connections** (`/account/models`, Classic and Modern, scope workspace): the six roles as cards showing the model **in force today** (from `GET /api/models/bindings`), the setting that decided it, data class, what it may be sent, a cost line from the model's price and the traffic you enter (unknown stays unknown), fallback, status, a Recommended badge and a plain-words Explain; a connections list with a Test button and a words-only verdict; guided setup with three doors (local small model with loopback discovery, hosted API, own OpenAI-compatible endpoint) where the credential is a reference only and the core's refusal of a pasted secret is shown as written; binding a role with a check that explains a refusal (a third-party model receives no content unless its connection allows it), a spend cap and a fallback; and a small-model helper (`slm-worth-it`, `cost-estimate`). Every fixed-set field is a dropdown from `GET /api/models/schema`. The page says plainly that a **stored** binding is recorded and applies when roles are switched on (coming); only the setting-derived bindings are in force today.
- `explain` (Rust, `cc-models`) now carries the recommendation (`tier`, `recommended`, `reason`) and `GET /api/models/roles/{role}/explain` passes it through. Feature map row `model_connections` (Platform, community, always on) owns the `/api/models/*` routes of the page; the community snapshot gains that one row.
- Tests: `modelConnections.test.js` (pure logic), `modelConnectionsRender.test.js` (every state, server-rendered); the nav, label and why-text tests count the new row (declared: one console row added to Integrations and identity).

### Changed (E3 follow-up: org, workspace and install narrowings are enforced)
- **A narrowing now refuses requests.** `cc-policy::feature_control::scope_gate` (Rust) decides: a request to a route a switchable feature owns (longest route prefix; the feature or any prerequisite narrowed) answers HTTP 403 `feature_disabled_for_scope` with the feature id, the level (`install | org | workspace`), the reason (`disabled_by_scope`, `disabled_by_install`, `needs:<id>`), plain-words `why` and `see: "GET /api/features/state"`. Core and safety rows (including every `/api/features` route) are never refused, so an admin cannot be locked out of the Features page. The `CapabilityGate` middleware calls it after the capability check.
- **`narrowing_resolve`, `scope_hidden` (Rust)**: the precedence of the stored records (active only; install over org over workspace) and the pages an admin switched off for the caller. Tests cover the system/org/workspace x narrow/lift x kill matrix.
- **`GET /api/features/state` honours the caller's org and workspace narrowings** (it read only install-wide ones), and each state carries `why`. `GET /api/capabilities/effective` adds `features_off` and `nav_hidden`; Modern and Classic hide those pages (`nav:<key>`, fails open when unread).
- **Cache**: narrowings are cached per workspace for 5 seconds and dropped on every switch or kill in the process, so a switch takes effect on the next request there and within 5 seconds in another process. An unreadable store fails open (the feature stays as the install says) and is retried after 2 seconds.
- Not yet enforced: the proxy and the embedded library do not read `cc_feature_state` (see the guide).

### Changed (navigation follow-up: one path per page, scope-aware Admin)
- **Compare runs** is only a tab of Runs now: its sidebar child is gone (`/runs/compare`, the palette and Quality's "Compare evaluated runs" are unchanged). **Debug** moves under Runs as its one child (a view of runs); the one-time debug setup stays at `/debug/setup` and in Connect's "See also". Incidents stays its own row (Runs and Incidents already link to each other).
- **Admin is one area whose content depends on the role (Modern):** a workspace admin sees an Admin entry with only the **Workspace** section (General, Members, Workspace catalogs, Workspace tokens, Workspace evaluation); an organization admin sees that section above the console groups, with the workspace Control tower under Organization; members and viewers have no Admin entry (the workspace settings stay in Ctrl+K). A gear on the workspace card opens the Workspace section. URLs, server checks, role-view keys and capability names are unchanged.
- Sidebar polish: the parent row and the submenu holding the current page read as active; the gear hides in the collapsed rail.
- Tests: a reach matrix test (`navRules.test.js`) fails when a sidebar row is also an in-page tab of another row's page (read from the hub sources, with the Applications exception recorded), plus scope-aware Admin tests; the local nav baseline is regenerated (Compare runs row removed, Debug now a child of Runs).

### Added (track G-D: Enforcement coverage, on the Feature Map and the nav rules)
- **`cc-observe::coverage` (Rust)**: one versioned classifier puts every recorded model call node in a bucket (governed, bypass, degraded, unsigned, unknown); `compute` returns coverage, attested share, trend, week-over-week, breakdown, target status, with honest `no_traffic` (never 100%) and `not_measured` bypass (never zero); `alert` is a hysteresis state machine (fires once per episode, clears with a margin, ignores days under the minimum calls); `validate_target` holds every bound. Tests: `coverage_counts_match_hand_count`, `coverage_zero_calls_is_no_traffic`, `coverage_degraded_node_counts_against`, `coverage_unsigned_batch_counts_against`, `coverage_tripwire_absent_not_measured`, `coverage_each_marker_row`, `alert_fires_once_per_episode`, `alert_clears_with_margin`, `alert_ignores_days_under_min_calls`.
- **One Feature Map row**, `enforcement_coverage` (Governance, community, on by default, read-only), owning the `coverage` page, `/api/governance/coverage` and the `CC_ENFORCEMENT_COVERAGE` setting. Admin > Features lists it under Governance with its switch (install, organization, workspace; the per-scope narrowing also stops the routes for that workspace) and a link to its page.
- **Page**: **Enforcement coverage** is one row in the Govern group (both shells, every mode; `/governance/coverage`, application detail below it): tiles, a captioned table lowest first, trend lines with a sentence for screen readers, a window picker, an application detail with the breakdown and a target editor; loading, error with retry, switched-off, denied, empty states.
- **Tables** `cc_coverage_daily` (recomputable roll-up, idempotent) and `cc_coverage_targets` (none by default, alerts off), both scope-ladder row security, in the RLS inventory with a leakage test. Capability `govern.coverage` (nav `coverage`; viewer presets). Alerts go through the existing alert feed and outbox; a target change is audited before it is applied.
- Docs: *Enforcement coverage* guide, settings, API and generated Feature map reference rows.

### Changed (navigation and the Admin console)
- **System map removed**: the Observe row, page, route and Overview card are gone; `/system-map` opens the Overview. `GET /api/system/map` and `cc-policy::system_map` stay (the Admin home reads node states from it).
- **Control tower** is an Observe row again. **Debug** is a Build row; its **Debug setup** page is an Admin console row (Platform settings, URL unchanged). The **Incident detector** settings moved from the Incidents page to Admin, Platform settings (`/account/incident-detector`, `/settings/incident-detector` locally); the Incidents page keeps its state line and a link.
- **Admin home** has a **How it fits together** guide: setup order, depends-on and feeds per page (`cc-policy::admin_flow`, `GET /api/admin/flow`), a diagram and done or not done states.
- **Detections carry their run**: `cc_anomalies.run_id` (the Rust core picks it: `lifecycle("primary_run")`), `run_id` on `GET /api/anomaly/detections` and on incidents; a run chip on the Anomalies page and the incident views.

### Added (System map: how it fits together)
- **`cc-policy::system_map` (Rust)** builds a live, honest map of how this install's pieces connect: six layers (Sources, Enforce, Record, Review, Integrate, Extend), each part with a real status (`on`, `off`, `idle`, `degraded`, `error`, `unknown`), the plain-words reason when it is not on (the Feature Map's "why disabled" words), counts and the page that sets it, edges that say what flows (metadata only, or metadata and content) under which privacy mode, and a list of gaps (no application, proxy unreachable, bypass seen, unlabelled runs, no connectors, a failing connector). A fact that could not be read is `unknown`, never fine.
- **`GET /api/system/map`** (read permission, workspace scope): Python only gathers the live facts (proxy reachability, 24 hour path counts, applications, clients, connectors with health, model roles, open incidents, workspaces) and calls the core.
- **Observe > System map** page (Diagram and List views, empty, loading and error states, keyboard accessible, stacks on a narrow screen) and a **How it fits together** card on the Overview with a Related link. Registered in the Modern and Classic shells, the role-view `nav:system-map` surface (with the overview capability), the Feature Map (`system_map`, Observability) and the page search.
- Docs: concept page [How it fits together](docs-site/docs/concepts/how-it-fits-together.md).
### Added (trust data)
- **Invoice reconciliation.** Import a provider usage export (Anthropic, OpenAI, AWS Bedrock / Cost Explorer; CSV or JSON; a file only, no live API call) and compare it per day and per model with the provider-reported usage the proxy recorded: absolute and percent difference and a status `ok` (<= 1%), `review` (1 to 5%), `mismatch` (> 5%), decided in Rust (`crates/cc-trust`, table-driven parsers) with thresholds `CC_RECONCILE_OK_PCT` / `CC_RECONCILE_REVIEW_PCT`. Admin-only routes under `/api/account/reconcile/*`, `context-compiler reconcile import FILE --provider anthropic|openai|bedrock` and `reconcile report` (exit 0/1/2 for ok/review/mismatch), and an Admin console page **Reconciliation** under Data and telemetry. Tables `cc_invoice_imports`, `cc_invoice_lines` (metadata only, org-scoped).
- **Trust labels.** Every run payload, the overview and the path split carry an additive `trust` object (`proxy_observed`, `client_reported`, `client_reported_unsigned`, `estimated` with an `unpriced` flag, `shadow_measured`), decided in Rust from the run source and the metric; one shared badge with a tooltip shows it on Runs, Overview and the path split.
- **Sampled shadow runs (off by default).** `CC_SHADOW_RUNS` + `CC_SHADOW_CONSENT` + `CC_SHADOW_SAMPLE_PCT` + a hard daily cap `CC_SHADOW_CAP_CENTS` (and kill switch `CC_SHADOW_KILL`) gate re-sending a sampled request uncompressed to measure the real saving; the gate is Rust and runs before any call, the money is held before the provider is called, caps write audited events. Decision, caps, recording and tests are built with a fake provider; the live proxy is not wired to it (see how-we-count).
- **Tamper evidence for embedded usage.** The SDK signs each usage batch (HMAC over the canonical bytes, host id and a sequence number; `cc-embed` `signing`, ops `batch_sign` / `batch_verify`); the dashboard verifies, records the verdict in `cc_ingest_batches`, refuses a bad signature or a replayed sequence number, flags gaps and downgrades, and accepts unsigned legacy clients labelled `client_reported_unsigned`. Runs record `ingest_trust` (signed, unsigned, mixed).
- **How we count** (docs concept page): how each metric is computed, labels, reconciliation thresholds, shadow runs, signing, and what none of it can prove.

- **Shadow runs take their model from Model connections:** a new `shadow` role (off, needs a priced model) is bound under Admin console > Model connections; there is no shadow-model setting and no binding means no call. Feature Map rows `shadow_runs` (risky) and `invoice_reconciliation`.
### Added (tracks E10 + E13 + E14, foundation slice: extensions)
- **`cc-ext` (Rust crate)**: the extension manifest (`cc-extension.json`, YAML accepted) with strict validation (unknown fields refused, every problem has a path and a stable code, no secret value echoed); a **closed permission set** with risk computed in Rust (egress, content access, writes and code are risky); the permission **diff** of an update (widening re-reviews, a risky addition needs approval again); content hash, per-file hashes and an optional **Ed25519 signature** (unsigned is allowed locally and labelled; a mismatch is always refused); the install **lifecycle** state machine (installed, reviewed, enabled per scope, disabled, removed, kill) with a second approver for risky permissions on a shared install (reuses the feature-switch rule); declarative packs (connector presets, dashboards and widgets validated by the existing registries; judge and rule sections accepted and stored, not applied yet).
- **Out-of-process contract v1**: HMAC-SHA256 signed calls, versioned request and response schemas for connector, judge and enrichment, data minimisation (granted metric groups only, content keys stripped), the declared-egress check (undeclared hosts and redirect hops refused, then the connector egress rules), fail-open on timeout or error (only an explicit audit sink may fail closed), and a **conformance suite** (`cc ext test`) with seven cases.
- **Admin API** `/api/extensions/*` (admin only, audit first, scope-ladder tables `cc_extensions` and `cc_extension_state` with RLS inventory and leakage tests); Feature Map rows `extensions` and `extensions_remote` (both OFF, settings `CC_EXTENSIONS`, `CC_EXTENSIONS_REMOTE`); Admin > Extensions page (Platform settings group).
- **CLI** `context-compiler ext init | validate | test | pack | keygen | install | list | review | enable | disable | remove | kill | unkill` with templates for a declarative pack and an out-of-process connector in Python (standard library only), and notes for Go and Rust.
- Docs: guides "Build an extension" and "Build a connector" (the contract), concept page "Extensions and safety", contribution guide for the planned `cc-extensions` index.

### Added (track E3: Admin Features switches)
- **`cc-policy::feature_control` (Rust)**: `feature_plan` answers what a switch would do before it is confirmed: the dependency cascade (turning a feature on turns its prerequisites on; turning one off lists the features that stop), what blocks it (core row, setting an environment variable locks, a lower level cannot widen what a higher one narrowed, a prerequisite that cannot be turned on here), whether it is risky, and the exact writes. `approval_json` is the separation-of-duties decision. Tests: `feature_plan_cascade`, `risky_needs_second_approver`, `env_locked_not_switchable`.
- **Per-scope switches** (install, organization, workspace; narrowing only) kept in the new `cc_feature_state` table (scope-ladder row security, in the RLS inventory with a leakage test). At the install level a feature with a setting writes through the instance-settings registry, so environment locks and Live/Restart labels still apply. Kill switches are live, bypass approval and are audited.
- **Risky features need a second approver on a shared install** (requester and approver differ); a local single-user install confirms in the dialog. A single-administrator install can opt in with `CC_FEATURES_SOLO_APPROVAL=1`: audited as SELF-APPROVED. Turning a feature off never needs approval.
- **Audit first**: `feature.set|kill|request|approve|reject|cancel` rows are written before any change and the change is refused when the audit write fails.
- **Routes** (admin, `config`): `GET /api/features/control`, `POST /api/features/plan|switch|kill`, `GET /api/features/requests`, `POST /api/features/requests/{id}/approve|reject|cancel`. New capability `features.manage` (Admin role). `GET /api/features/state` now reports install-wide switches. **`context-compiler features plan|enable|disable`**.
- **Admin console > Features** (Platform settings): rows by pillar with a switch, state chip, kill switch, plain-words why-disabled, dependency preview dialog, risky-approval requests and an audit link; the older switchboard stays below it. Guide: *Turning features on and off*.
- Nothing changes until a switch is used: Community is still everything on by default.

### Added (track E2: the Feature Map)
- **`cc-policy::features`, the Feature Map (Rust)**: one table that joins the features switchboard catalog, the instance-settings registry, capability ids (`kind:name`), the dashboard nav keys and the API route prefixes. Each row has id, name, pillar, edition (`community` or `enterprise`), `requires` (acyclic), fresh-install default, risky flag, kill switch, gate type, owned nav keys, routes and settings. Tests keep it honest: unique ownership of nav keys, settings, routes and capability ids, `requires` resolves and has no cycle, no row is a safety control, a community fresh install is pinned by a snapshot (`community_snapshot_unchanged`).
- **`feature_state`** answers `{available, enabled, allowed, reason}` per row (reasons: `not_in_edition`, `shared_only`, `needs:<id>`, `disabled_by_install`, `disabled_by_scope`, `excluded_by_policy`, `killed`, `flag_off`, `role_lacks:<permission>`). Editions are recorded but NOT enforced: Community equals today, nothing is removed or gated.
- **`GET /api/features/map`** and **`GET /api/features/state`** (read permission), and **`context-compiler features list|explain <id>|docs`**; `capabilities` stays as before. The Feature Map reference page `docs-site/docs/reference/features.md` is generated from the table and a test fails when it is stale.
- The dashboard context flags (`modern_ui`, `widget_dashboards`, `judges_rules`, `role_views`) are now decided by the map; their values are unchanged.

### Changed (vocabulary and navigation rules, track E1)
- **One word per concept** (label changes only; routes, role-view page keys, `nav:<key>` surfaces and server capability names are unchanged): the Admin page **Capabilities** is the **CapMesh registry**; **Collections** (Admin) are **Catalogs** (the product word for a catalog is now Catalog everywhere: Organization > Catalog > Namespace > Asset; the judges' Collections under Quality keep their name); **Connectors** are **Data connectors**; the Admin home is **Admin home**; the plain-install admin audit is **Admin activity**; the Tools tab "Registry" is **Tool directory**. "Registry" alone is no longer used in user-facing text (tests fail on it). The CLI keeps `capabilities` as the name of the feature-switch commands.
- **Pages at two scopes are named by scope:** Control tower, Agents and Tools are "(workspace)" or "(organization)"; Cost and Audit already differ by name. The two comparisons are **Compare runs** and **Compare evaluated runs**; the cost tab "Overview" is **Cost overview**.
- **One sidebar row per page.** Modern: the tabs of a page (Runs, Incidents, Debug, Quality, Safety, Cost, Audit, Connect) are no longer repeated as sidebar sub-rows (the page draws them; the palette and the current-page highlight still know them); the Connect row's duplicate "Overview" child is gone; the Control tower pair is told apart by scope instead of a renamed row. Classic: the top-strip **Catalog** area is gone (Explore is a row of the Dashboard sidebar, `/catalog` still opens it); the Connect page's **Applications** tab shows only on `/connect/applications`.
- **New URLs that redirect:** `/account/capmesh`, `/account/collections`, `/account/data-connectors` open the renamed pages (alias table `VOCAB_ALIASES`; every earlier redirect is unchanged).
- Tests: `navRules.test.js` (`nav_labels_unique`, `nav_single_sidebar_row`, `vocabulary_no_bare_registry`), the alias-table test in `routeAliases.test.js`, and `role_caps::tests::nav_labels_unique` (Rust). IA ledgers: the label changes are declared with reasons in `docs/handoff/build-ia/admin-ledger.json` (`removed`), two known-problem entries of `ia-known.json` are dropped because the text matches the baseline again, and `localNavBaseline.json` is regenerated (it was stale since the Connect menu change).

### Added (connector framework, track E4)
- **`cc-integrations` (Rust) and Admin > Integrations.** A typed connector contract (kind, family, direction, scope, failure mode), a config schema served at `GET /api/connectors/schema` (fixed sets are dropdowns), secret **references** only (`env:NAME`, `file:/path`; a pasted value is refused and never echoed), the cc-catalog egress check on every target, a retry plan with backoff and jitter, bounded-buffer admission (fail-open drops and counts; fail-closed only for audit sinks), metadata-only dead letters, per-connector health, a content-free Test and audit entries (`connector.create|update|enable|disable|test|delete`, written first). The alert Webhook, Slack, Teams and the OpenTelemetry export settings are the first kinds; their message formats and retry classes match the existing senders (parity tests). Routes `/api/connectors/...` are admin-only and answer 404 while the new `CC_CONNECTORS` setting is off (`auto`: on in a local install, off in a shared one; no connector exists until one is added). Tables `cc_integration_connectors`, `cc_integration_state`, `cc_integration_dead_letters` sit on the scope ladder with row-level security (the older `cc_connectors` table is the Databricks data connectors and is unchanged). Docs: Concepts > Connectors, Guides > Build a connector. Verified against a local stub vendor only; no real Slack, Teams or OpenTelemetry backend was called.

### Added (Model connections, track E16)
- **`cc-models` (Rust):** a model **connection** (provider, endpoint, a credential reference `env:`/`file:` only, data class local / self hosted / third party, prices where blank is unknown not zero) and six **roles** (Upstream, Judge, Compressor, Classifier, Router, Embedder), each bound to a connection and model with a fallback, a daily spend cap and a data-handling guard decided in Rust (`metadata_only` / `redacted` / `full`; a third-party connection gets no content unless its own `content_allowed` says so and the scope's policy permits). Twelve provider presets and a schema for the UI's dropdowns, Recommended rules per role, discovery parsing (Ollama and OpenAI-compatible), the content-free Test, `slm_worth_it`, the fail-open-to-deterministic rule and the spend gate.
- **Migration by wrapping:** the existing `CC_EVAL_JUDGE_*`, evaluation-judging, `CC_CLARITY_JUDGE_*` and `CC_UPSTREAM` settings are shown as the role bindings in force, read-only, with the setting that decided each. Their behaviour is unchanged; parity tests build the real judge, clarity config and upstream from the same settings and compare.
- **Tables and API:** `cc_model_connections` and `cc_model_bindings` on the scope ladder with row-level security, `cc_model_use_day` for per-day counters; admin-gated `/api/models/*` routes (access and scope tables updated); `context-compiler models list|test|explain`; concept page **Model connections**. Stored bindings are recorded and not yet followed by the judges, proxy or compressor (later tracks); the Admin page is not built yet.

### Added (Tier 2: self-hosted for an organization)
- **Guide: Deploy for your organization** (`docs-site/docs/guides/deploy-for-your-organization.md`): architecture, secrets, Postgres, proxy then dashboard, creating departments, workspaces, users, tokens and budgets through the API, checks, TLS with Caddy and nginx, SSO pointers, backup and restore, upgrades, sizing, a hardening checklist and troubleshooting. Written from a run on a scratch shared-mode stack (scripted provider, no spend); every section says what was verified and what was not.
- **`deploy/docker-compose.org.yml`** and `deploy/org.env.example`: one host, one replica each of Postgres, proxy and dashboard, loopback publishing for a reverse proxy, file secrets, the embedded-SDK signing key, dropped capabilities, the proxy started before the dashboard. Checked with `docker compose config` and its Postgres service; the two images were not built from it.

### Fixed (found deploying from the documents)
- **`context-compiler runtime-key init --dir`** now also prints `CC_RUNTIME_SECRETS_DIR`: the `file:` reference it printed is refused at start-up unless that folder is set.
- **The customer guide's install order** said a dashboard creates the base tables and ran `db setup-roles` before any table existed (it stops with "no single schema holds the cc_ tables"). The first proxy start creates them; the guide now starts one proxy first.
### Added (configurable, governed judges)
- **A judge is a configurable definition.** Kinds: model judge, built-in clone, deterministic check (regular expression, contains, length, JSON valid, JSON schema, PII, secret, run by the Rust scanner with no model call and no cost) and webhook (defined, reviewed and dry-run; the engine has no webhook caller yet). Per judge: pass threshold, fail actions (flag, tag, alert; blocking is listed as not available), a daily cap and timeout, retries, fail-open or fail-closed, what it may see and whether a reason is kept, an applies-to filter, owner, team and tags, and a minimum pass rate that records a breach. `{{input}}`, `{{output}}`, `{{context}}` and `{{tool_calls}}` are accepted. A judge saved before this behaves exactly as it did.
- **Governance.** Review stages draft, in review, approved, active, retired with separation of duties (the author cannot approve), history with a field diff, and one-click rollback that moves the rules pinned to the version it replaces. New role capabilities `judges.author` and `judges.approve` (registry actions, admin preset). A per-organization and per-workspace judge policy: required approval, provider and model allowlists, webhook rules, locked slugs, an enable list, reason storage, caps and a rate limit; checked on save, on approval and before every call. Org and department judges for org admins.
- **Money.** The spend gate gained a per-judge cap, an organization cap and a rate limit (`judge_cap`, `org_cap`, `rate_limit`); a cost forecast shows sample x volume x price before enabling.
- **Quality and reporting.** A dry run with a scripted reply (no model, no spend), saved test sets with human labels giving agreement, precision, recall, F1 and kappa, judge-versus-judge disagreement, per-judge trend, failures with run links, CSV and JSON export, and portable `cc.judge/1` import and export; `context-compiler judge check` validates a file offline.
- **Audit.** Every judge change writes an audit row before it applies, with the actor, scope, stage and body hashes, never the prompt.
- **The model comes only from Model connections.** A judge no longer picks a provider or a model: it follows the `judge` role (workspace binding, then organization), resolved by the new `resolve_role` operation in `cc-models` (price, credential reference and the role's own fallback included). The organization's model allowlist is checked against the model the role resolved to, before every call. A role bound at metadata-only handling refuses to send content (`model_handling`). Without a stored binding the Settings > Evaluation model stays in force.
- **Breach alerts through connectors.** `config.breach.connector_ids` names alert connectors (Slack, Teams, webhook); the first breach of the day is sent through the connector core with a content-free message, retried and dead-lettered by the connector framework. New Feature Map row `judge_governance` (risky, requires `judges_rules`).
- Judges stay off by default (`CC_JUDGES_RULES`). New docs pages: Configurable judges, Judges for your organization.

### Changed (sidebar structure)
- **One Connect menu:** the Connect group (now labelled **Build**; ids and role-view keys unchanged) has a single expandable Connect row over Overview (the hub with Sources / Routing / Playground tabs), Applications, Explore, Agents, Projects (and Tools when Explore is hidden). Hidden-by-role children stay hidden; no children and no hub hides the row. Classic shows the same pages as indented rows under Connect.
- **Compare runs** is a child of Runs (Observe), no longer a row in Evaluate; `/runs/compare` is unchanged. **Control tower** moved out of Observe into the Admin console under Organization (Modern) / the Admin group (Classic); `/control-tower`, `/monitor` and the `control-tower` role-view key are unchanged. Modern group headers lost their chevron; only expandable rows have one.

### Changed (Connect menu)
- **Tools is folded into Explore:** the Tools sidebar row is gone (Classic and Modern) while Explore is shown; Explore carries a "Tools and MCP servers" link to the same page. `/tools`, `/w/<ws>/tools`, page search and the `tools` role-view key are unchanged, and a role view that shows Tools but not Explore keeps the row. Projects is kept: it is membership and catalog binding for runs, not a second Applications list.

### Fixed (known gaps)
- **Tool verdicts made outside a run are now stored.** The AWS AgentCore Gateway `request_interceptor()` and the Copilot Studio webhook open a minimal, content-free run per verdict (`cloud_gateway_hooks.scoped`), so the verdict becomes a `cc_tool_decisions` row and the dashboard's tool-decision summary counts it. The verdict itself is unchanged. The two example READMEs and the demo runner no longer describe this as a gap.
- **The `degraded:control_plane_outage` marker is recorded even with no run in scope** (it gets a run of its own).
- **Embedded `turns` now equals the proxy's (G2 closed).** The embedded runtime counts turns started with the proxy's definition (Rust, `cc-embed`), from the request's message list, content-free; it was the history's prompt count. Left open: Node SDK `compression_tokens_saved` is deferred (no Node work now); `docs/autowire-parity.md` G1 states the exact status.

### Changed (one Admin console)
- **One Admin console** replaces the Account console, the R1 Admin console and the instance half of Settings, with six task groups: People and access, Organization, Platform settings, Security and compliance, Data and telemetry, Integrations and identity. Every page carries a scope tag (Organization, Instance, Workspace, Personal) and the console opens on a home page that lists them. The sidebar row Settings is now **Workspace settings** (the page of the workspace you are in). Classic and Modern read one source (`ds/adminLayout.js`). Old URLs keep working.
- **Fixed:** in shared mode the instance Settings pages (Configuration, Evaluation, Telemetry, Content privacy, Re-identification) had no route; they are now pages of the Admin console (`/account/configuration` and so on) and the old `/settings/...` URLs redirect to them.

### Added (easy setup: `cc up`, a packaged proxy, an honest autowire)
- **`cc up` / `cc status` / `cc down`**: database, dashboard and proxy started in order, each waited for, idempotent, with local defaults
  (ports 8741 / 8760, state in `~/.context-compiler/up/`). The admin password is created the dashboard's way but written to an owner-only
  file, never to a log. The database is an embedded Postgres (`pip install "context-compiler[local]"`, no Docker), else a Docker container, else
  `--dsn`; with none of them `cc up` says so and lists the three ways out. `cc proxy` runs the proxy from the installed package.
- **The wheel carries the proxy** (`context_compiler/_proxy/`) and the dashboard bundle; `python/build_wheel.py` is the wheel build step and checks
  the result. `cc demo` runs every mode from a plain pip install (no source checkout) and uses the embedded Postgres when there is no Docker.
- **`CC_AUTOWIRE_ON_OUTAGE=allow|block`**: what a model call does when the control plane goes away after start-up. Default `allow` for a loopback
  control plane, `block` for any other; `allow` sends the call ungoverned, counted and logged as degraded until the control plane answers;
  tool checks and definite refusals always block. Clients created before the import line are governed in place (`CC_AUTOWIRE_ADOPT=0` to turn off);
  `importlib.reload` no longer wires twice.
- **`cc init`**: finds the `cc up` stack (URLs, workspace, password file) so it needs no flags; a second run mints and writes nothing; conflicting
  existing settings are listed and need `--force` under `--yes`; other `ANTHROPIC_CUSTOM_HEADERS` lines are kept; `--undo` refuses files you edited
  since (`--force` overrides); a missing `~/.claude` / `~/.codex`, a BOM, CRLF, WSL and "no terminal" are handled; the core adds
  `CC_RUNTIME_ALLOW_LOOPBACK_HTTP=1` for a plain-http loopback dashboard (without it the runtime refused the URL `cc init` wrote).
- **`cc doctor`**: `proxy_token_valid` is measured with the proxy's new loopback route `GET /__cc_whoami` (its own token resolver answers; nothing is
  forwarded or echoed).

### Fixed
- `cc init` printed the unchanged lines around its diff, so a provider key in `.env` or Claude Code's settings reached the terminal and CI logs;
  every secret-looking value is now shown as `<hidden #hash>`.

### Added (autowire: one-line integration, `cc init|doctor|demo`)
- **`import context_compiler.autowire`** (or `context_compiler.autowire()`): governs every provider client and applies the framework hooks from
  `CC_URL` + a credential (+ `CC_APPLICATION`), read from the environment or the `.env` `cc init` wrote. Fails soft: no configuration, a dashboard
  that is down or a refused credential is one warning and the application runs unchanged; `strict` stays opt-in. See `docs/autowire.md`.
- **`cc init [--embedded|--proxy|--hybrid]`** shows the exact diff first, asks, writes a timestamped backup, mints the application credential
  and/or proxy token, writes `.env` and the Claude Code / Codex client config; `cc init --undo` restores. **`cc doctor`** checks the wiring per mode
  and says what to fix (verdicts decided in Rust). **`cc demo`** runs the real pipeline on a throwaway stack with a labelled scripted provider (keyless)
  or `--live`.
- **Hybrid attribution.** `POST /api/w/{ws}/applications/{id}/proxy-token` mints a proxy token of the application's own principal, so Claude Code through
  the proxy and embedded agents belong to ONE application; the agent registry carries a `source` marker (`embedded`, `proxied`, `both`) decided in Rust
  (`agent_source`). New applications get their own project, so a credential works as soon as it is issued.
- `cc` console script, `docs/autowire-parity.md` (proxy vs embedded, every difference listed) and a parity test that fails when the list goes stale.

### Added (role-based views, flag `CC_ROLE_VIEWS`, off by default, shared mode)
- **Roles carry views.** Custom roles list permissions (capabilities), an experience profile (landing, density, pins) and an owner node;
  presets (`admin`, `operator`, `viewer`, `pusher`, `custodian`) expand to today's permission sets. Roles are versioned (history, revert),
  archived instead of deleted when in use, and every change shows its diff and who is affected before Save.
- **Server-first enforcement.** A restricted person is refused with 403 `capability_required`, `aggregate_only` or `preview_read_only`;
  resources outside the caller's scopes stay 404. `GET /api/me/view` drives Classic and Modern navigation and the landing page.
- **Preview as role** for holders of `roles.manage` (read only, audited), and a merged Roles page.
- Migration is additive (columns on `cc_custom_roles`, table `cc_role_versions`); turning the flag off restores the old experience with no data change.
  See `docs/enterprise/ROLES.md`.
### Changed (proxy hardening, deploy-gated)
- **Interrupted streams are recorded and charged.** A streamed call that ends early now keeps its usage row with
  `completion`, `termination` and `usage_basis`. A call that saw no usage is charged the proxy's estimate
  (`usage_basis` `estimated`), where before it was charged nothing.
- **Deploy the native core together with the proxy.** With an older core, `completion` stays NULL (unknown), and
  success follows the HTTP status as before.
- **Usage rows and spend rise.** Interrupted streams now write a usage row (partial, or `estimated` when no usage
  arrived), so spend, request counts and usage-row counts rise slightly.
- **Changed numbers on the reliability and errors series.** `stream_failed` is now counted at the forward step's time
  (the same bucket as the request), and `failed` never exceeds a bucket's `requests` (rates are capped at 100 %).
- **Failure rates rise.** Reliability and failure-rate figures now count streams that ended incomplete as failures, so
  rates go up and alert thresholds fire sooner. That is the true rate: an unfinished stream used to count as a success.
- **The database role must own `cc_llm_usage`** so the proxy can create the `idem_key` unique index (`CREATE UNIQUE
  INDEX CONCURRENTLY`). If it does not, create the index by hand (see `docs/handoff/proxy-hardening/RELEASE.md`).
  Until the index exists, replays are not deduplicated.

### Added
- **Agent planning and prompt effectiveness.** The run page shows each run's plan (items, done, in progress, re-plans, "plan not recorded" when the proxy has no snapshot) and a sub-agent tree with each node's own cost and time. Cost > By agent gains a sub-agents and plans section and a prompt-effectiveness section, one column per client: cost, errors, repeats and quick follow-ups after each human prompt, a waste index shown next to its components, and its relation to the clarity score (never a claim about satisfaction). `GET /api/runs/{id}/delegation`, `/plan`, `/api/delegation/summary` and `/api/prompt-effectiveness`; Run Advisor rules for plan churn, an abandoned plan, work after the plan finished, serial sub-agents, a costly sub-agent type, quick follow-ups and low-clarity waste. Runs list and Overview show open runs quiet for 5 to 25 minutes (`GET /api/runs/stale`; worded as "no activity", never as dead). Computed in Rust (`cc-analytics` `delegation` and `prompt_outcome`, `cc-rules` `plan_shape`). Opt-in capture of plan item text (`capture_plan_text`, org floor `allow_plan_text_capture`, off by default, audited, secret-guarded, shown to `content` holders only; not yet wired to the proxy); `cc_privacy_settings` gains two nullable columns for it (additive, `ADD COLUMN IF NOT EXISTS`), and `cc_plan_snapshots` is a new additive table. The embedded SDK gains a run tree and two content-free upload kinds, `agent` and `prompt_score` (rule dimensions only: no clarity, no text); additive, no existing table altered.
- **Data sources panel and header chip.** `GET /api/sources` reports the proxy (answering, ready, version, loader failures,
  last request, requests per minute, replicas), embedded SDK hosts and placement, the MCP and A2A gateways, OpenTelemetry
  export and debug mode. A panel at the top of Settings and a chip in every page header show the worst state (green, amber,
  red, grey) with why and since when; a page that says "No data available" adds the cause when a source is down or silent.
  A source this install never heard from reads "Not set up or never seen", never broken. States and the chip are decided in
  Rust (`cc-scale` `sources`); the silent-after limits are `CC_SOURCES_PROXY_SILENT_S`, `CC_SOURCES_EMBEDDED_SILENT_S`
  and `CC_SOURCES_GATEWAY_SILENT_S`. `/__cc_status` gains `debug.enabled`.
- **Run path.** `cc_runs.path` (nullable, additive) says how a run came in: `proxy`, `embedded`, `gateway`, or `hybrid` (more
  than one). Set when the row is written; runs from before read "not recorded" and are never guessed. Badge on the Runs list
  and Run page, a Runs filter, a split by path on the Overview, and "last seen via" on Connect.
- **Origin clean-up.** Runs that started before the first classified run (their `origin` was only the column default) now read
  `legacy` ("recorded before classification"), with an empty client set to `legacy` too; both are left out of every
  percentage. New `cc_runs.origin_reason` (`continued`, `hook`, `notification`, `nudge`, `no_prompt`) says why a new run's
  origin stayed unknown, and the Overview shows the unknown rate as a coverage figure.
- **Run ETA.** A running sub-agent now shows how much longer it will take: "~11 min left (4-17 min)", with the group it is based on and
  how often that estimate was right on recent runs (`right N of M`). Time counts only while the agent works (gaps over 5 minutes
  are a person waiting and count as zero); silent 3-5 minutes shows "maybe waiting" with the countdown paused, longer shows
  "waiting since 14:02" with no countdown. A kind with fewer than 30 finished runs (main sessions) says "not enough history"; a range
  whose held-out coverage is outside 75-85% is not shown. New routes `GET /api/runs/{run_id}/eta` and `GET /api/eta/live`,
  shown on the Run page, the Runs list, Overview ("Running now") and sub-agent rows. Computed in Rust (`cc-analytics` `eta`);
  settings `CC_ETA=off`, `CC_ETA_LIVE_WINDOW_S` (default 300). Durations and counts only, no content.
- **Key management with envelope encryption (BYOK).** An organization can keep its master key in AWS KMS, Azure Key Vault
  or Google Cloud KMS (extras `kms-aws`, `kms-azure`, `kms-gcp`). Encrypted mode then seals each stored value with its
  own data key and stores only the wrapped key beside it (`ccenc2:`, bound to org, workspace and column). Rotation
  re-wraps data keys without re-encrypting content; disabling or destroying the key makes the content unreadable with a
  clear refusal. The installation key stays the default and `ccenc1:` values still read. New table `cc_org_keys`,
  routes under `/api/account/key-management`, a Key management section on the Content privacy page. See
  `docs/key-management.md`. The adapters are tested against fakes only.

### Fixed
- **Phantom "conversation history changed" cache warnings.** `builtin.cache_loss_usd` priced any change to an earlier
  message or tool result as a re-cache of the whole prefix (~440K tokens, ~$1.72), and fired 93 times on one real run
  whose responses all still read the cache (~379K read, ~2K written). It now prices only the part from the first
  differing piece onward, as the provider's cache does, records where the history first differs (index, kind, piece
  counts; no content), and reconciles each prediction with the response's cache reads (`cache_resolution`): a
  prediction the response shows did not happen no longer adds its dollars to the run's guard totals.

### Changed
- **Pipeline revision 7: no-op items are now byte-identical (may cause a one-time prompt-cache rewrite after deploy).** `PIPELINE_REVISION` is 7. An item the compiler leaves unchanged is now forwarded with exactly the bytes it arrived with (before, a no-op could be re-serialized with a trailing newline or changed whitespace). After you deploy this version, a conversation already warm in the provider's prompt cache may be re-cached once, because its prefix bytes differ from the ones cached earlier; that costs one cache write per warm conversation and then bytes are stable. Deploy during a quiet period if that matters.
- **Doctor probe timeouts.** `context-compiler doctor` waits up to 5 s (was 2 s) for `/__cc_ready` and `/api/ready`, so a build-heavy host is not reported as not ready.
- **Security fixes that change Anthropic behaviour (C3 R3 CT10).** A secret or PII in a newly scanned place (text blocks of a list `system`, list `tool_result` items, `document` text blocks, earlier `tool_use.input` strings), and a secret in a reply's `tool_use.input`, is now blocked or redacted. These only refuse more, never less; none occurs in the existing golden entries.
- **Checkpoint epoch (CT29).** `PIPELINE_REVISION` is 6 (2 to 4 came with the code, document and table passes; 5 with the changed dedup key; 6 because a task term with a hyphen inside, like `ORD-9000`, now matches the table row or JSON record that holds it, so a sampled table or record array can keep a row it used to drop) and the compatibility fingerprint has a `types` component. A conversation pinned before the upgrade starts a new epoch once: one cold compile and one provider-cache miss. After that, bytes are stable again.
- **OpenAI chat completions are governed like Anthropic (CT19).** The proxy and embedded SDK now run the secret guard, PII vault, moderation, runaway guard, run attribution (usage rows carry `run_id`, the cost page attributes them), stream holdback and compression on OpenAI chat requests. **Behaviour change:** OpenAI requests that were forwarded as they came may now be compressed, refused (400, OpenAI error shape) or redacted, and compressed user strings end with the compiler's trailing newline. Node embedded now compresses too (it did not before).
- **Per-workspace context budgets (CT25).** `context_budgets` on the workspace (dashboard tab, `GET`/`PUT /api/w/{id}/context-budgets`, nullable `cc_workspace_runtime.context_budgets` column).
- **Responses API policy (C3 R4 RA12, RA15, RA17).** Per workspace `responses` policy (dashboard tab "Responses API", `GET`/`PUT /api/w/{id}/responses-policy`, nullable `cc_workspace_runtime.responses_policy` column, `responses` in the policy bundle): `server_history: refuse` answers 400 `responses_server_history_refused` to a request with `previous_response_id`, `conversation`, an `item_reference` or a stored prompt; `store: no_store` refuses `store: true` (400 `responses_store_refused`) and forwards `store: false` when the client says nothing. `background: true` is refused under every policy (400 `responses_background_unsupported`). New rule facts `request.server_history`, `request.item_references`, `request.stored_prompt`, `request.response_stored`, `request.responses_unknown_fields`; new trace step `responses_store`.

### Added
- **Stale-result truncation (`CC_STALE_TRUNCATE`, default OFF).** An opt-in proxy step (`stale_truncate` in the trace and
  the pipeline graph, Anthropic Messages only) that replaces OLD tool results and old Write/Edit tool inputs over 2 KB
  with a short deterministic marker (tool, id, size, hash, first and last 200 bytes, how to re-fetch). It is off by
  default because a cut in a warm cache makes the provider re-write everything after it at 1.25x instead of reading it
  at 0.1x (about 12x); live traffic is 96.7% cache reads. It therefore acts only when the cache is already cold
  (expired, model or system change) or the history is being rewritten from that point anyway, and a block cut once is
  cut identically on later turns so the new prefix stays cacheable. The decision, marker, cost model, caps and cut
  ledger are Rust (`cc-rules::stale`, `_core.StaleTruncator`). Switches: `CC_STALE_TRUNCATE=off|shadow|on` (shadow
  records what it would cut and changes nothing), `CC_STALE_TRUNCATE_ON_RISK=warn|block` (warn forwards unchanged and
  records; block answers 422 `stale_truncate_risk`; never in shadow), `CC_STALE_TRUNCATE_MAX_EXTRA_USD` (per-request cap
  on the worst-case rewrite cost, default 0.05, `0` = no cap), `CC_STALE_TRUNCATE_MONTH_EXTRA_USD` (monthly cap on the
  running estimate, additive table `cc_stale_truncate_month`; an alert at 80% and at the cap through the guard events;
  new cuts stop for the month, earlier cuts keep replaying), `CC_STALE_TRUNCATE_THRESHOLD`, `_KEEP`, `_RECENT_TURNS`,
  `_HORIZON`. Quality evidence is offline and synthetic only (`context_compiler.quality_stale`: recent, head/tail and
  re-fetched facts stay solved; a fact only in the cut middle is a detected regression). **No real-model run has been
  made: one (Sonnet/Haiku through the quality harness, owner key) is required before enabling `on` anywhere.**
- **Framework middleware for CrewAI, AutoGen, Google ADK and Semantic Kernel (Python), and Strands (Node) (R5b).** `govern_crew`, `govern_agent` / `govern_team` (AutoGen), `govern_agent` (ADK), `govern_kernel` and `context-compiler/embedded/strands` govern every model call of the framework's Anthropic and OpenAI clients and check every tool execution through the same Rust verdicts; one framework invocation is one run. Models and objects the runtime cannot govern (native Gemini in ADK, Azure, Bedrock, litellm-routed providers) are refused at attach with `unsupported_client`. Tested against a fake provider only; see `docs/framework-middleware.md`.
- **Provider profile registry (C3 provider adapters P0).** One table in Rust (`cc-policy::providers`, data in
  `crates/cc-policy/data/providers.json`) says per provider which wire family it speaks, which hosts are it, how it
  authenticates, where its usage numbers sit and, optionally, what its models cost. Built in: Anthropic, OpenAI, Azure
  OpenAI, xAI, DeepSeek, Mistral, Meta Llama API, Groq, Together, Fireworks, Perplexity, Qwen (DashScope), OpenRouter,
  Ollama, vLLM, each marked `verified` or `claimed` (`docs/providers.md`). `CC_PROVIDERS_FILE` (JSON or YAML) adds or
  overrides rows, validated in Rust: a bad file is refused whole, the previous table stays, and the audit is
  content-free. A profile cannot turn off any control. **Behaviour change:** the proxy (`CC_UPSTREAM`) and the embedded
  runtime (Python and Node, per call) now refuse a destination host that matches no profile with 400
  `unsupported_provider`; hosts that cannot leave the machine (loopback, `localhost`, `*.test`, `*.invalid`,
  `*.example`) are unchanged. A gateway or proxy host in front of a provider needs a profile row. Bindings:
  `providers_*` in `_core` and the Node addon, `context_compiler.provider_profiles`. Anthropic and OpenAI goldens are
  unchanged.

- **The OpenAI Responses API is governed (C3 R4).** `POST /v1/responses` and the stored-response and Conversations routes now get the secret scan, PII vault, content moderation, runaway guard, runs and compression in the proxy, embedded Python and embedded Node (RA1-RA40). Replies are scanned and restored; streams are held back, rebuilt and renumbered (RA22-RA27); retrieve, input items and cancel replies are scanned (`GET` retrieval is now scanned); built-in tool outputs are checked as indirect-injection sources (new facts `request.indirect_injection`, `request.builtin_calls_<tool>`, `request.mcp_authorization_present`, `request.mcp_server_ungoverned`). New table `cc_response_chain` (hashes and ids only, 30-day expiry) joins chained turns to their run. New guide `docs/responses-api.md`. **Cost fixes (F1, F2):** cached input tokens were read as zero and priced as fresh input, so historic non-streamed Responses rows were overcharged; streamed Responses calls were never charged. Both are fixed; a stream with no usage is charged on an estimate and marked (`cc_llm_usage.estimated`, additive column). Rows written before the fix are not rewritten. Built-in tool fees are counted, not priced. **New refusals:** unknown input item types (400 `responses_item_unsupported`), `/v1/responses/compact` and other ungoverned paths (400 `responses_path_unsupported`), `background: true` (400 `responses_background_unsupported`), a streamed retrieve with `starting_after` (400 `responses_resume_unsupported`), a held-back stream on a core without the observer (503 `stream_guard_unavailable`). **Open:** a Conversations write forwards non-item body fields without the secret scan (pinned by an xfail test).
- **Debug mode (slice 1).** Pause, step and continue on model requests in the proxy (`CC_PROXY_DEBUG=1`, off by
  default): fixed and conditional breakpoints (the guard rule condition language), `POST /v1/debug/breakpoints`,
  `GET /v1/debug/paused`, `POST /v1/debug/paused/{id}/continue|step|reject|stop`, timeout and concurrency limit,
  content-free held view, resume needs a `cc-catalog` privilege and every action is audited. Rust `crates/cc-debug`
  with PyO3 and Node bindings. Not yet: edit-then-continue, embedded-SDK holds, the dashboard panel.
- **Code and diff folds (C3 R3 CT24, CT8).** Over its budget (tool and agent output, O1 and above) a diff drops unchanged context beyond one line around each change and collapses generated files (lock files, minified bundles, snapshots), and code replaces function bodies with a marker that gives the line range (largest first, bodies that mention the task kept; Read output keeps its line numbers). Each fold adds one `[cc: ...]` note. Changed lines of other files are never dropped. The lossless diff step (dropping `index <sha>..<sha>` lines) runs at every level. Secrets are counted before any fold. `PIPELINE_REVISION` is 2: diff outputs changed, so a checkpoint pinned by revision 1 is discarded.
- **Document section selection (C3 R3 Task 12).** Over its budget (tool and agent output, O1 and above) a Markdown document keeps its outline (every heading) and the sections that rank highest by BM25 against the task; the others are replaced under their heading by `[cc: section "<heading>" (n tokens) folded]`. HTML is extracted first, then folded by section if still over. Base64 documents are counted (`request.document_binary`, `document_binary` in the facts and the runaway-guard detail) and never changed. `PIPELINE_REVISION` is 3.
- **Table and record sampling (C3 R3 Task 13).** Over its budget (tool and agent output, O1 and above) a table (CSV, TSV, pipe or Markdown) keeps its header and column statistics (computed over all rows) and as many rows as fit: rows that match the task first (best match first, ties by original row order), then the first and last rows; one `[cc: K of N rows kept (M matched the task, ...); D dropped; ...]` note gives the counts. A JSON array of objects (or the largest such array field of an object) is TOON first and, if still over budget, sampled the same way into TOON with a `[cc: K of N records kept ...]` note. Under budget the bytes are unchanged. Secrets are counted before rows are dropped. `PIPELINE_REVISION` is 4: five over-budget JSON items of the determinism corpus changed (i0528, i0529, i0532, i0533, i0534).
- **Context kinds and budgets in the compiler (C3 R3 CT23, CT25, CT28).** `process()` reports a context kind (`diff`, `table`,
  `document` and the older ones), the item's budget and whether it is over it (`budget_hit`); `budgets` (`{tool: {"*": n, name: n},
  code, document, table}`, 200 to 200,000 tokens or `null`) also sets the point where BM25 selection starts on tool output.
  `compress_body` returns per-kind item and token counts. The rule engine gains `request.context_items_<kind>`,
  `request.context_tokens_<kind>` and `request.tool_outputs_ungranted`. **Upgrade note:** the checkpoint compatibility
  fingerprint gains a `types` component, so a conversation pinned before the upgrade starts a new epoch once (one cold
  compile and one provider-cache miss).
- **Operator view of scale-out (C3 R3).** `/__cc_status.scale` (shared mode) gives one replica's view: its id, live
  replica count, readiness and failing checks, snapshot versions and ages, sync age, lag and errors, counter mode,
  single-use entries held and store failures, checkpoint read-through and late write-through counts, key
  fingerprints with the keys that differ from the oldest live replica's, and the connection budget. New page Account >
  Data plane (`GET /api/account/dataplane`, org admins only, 403 to anyone else) lists every replica seen in the last
  day with the same facts. New `docs/deployment/scale-out.md`: k replicas, round-robin and header-hash balancer
  configurations, readiness and drain, `replica_not_ready`, the shared keys, the connection budget, the bounds table
  and each store's behaviour when the database is down; `docs/data-map.md` lists the new tables. The connection
  budget now counts the checkpoint write-through writer (17 connections per replica by default, was 16), so the
  `tight` warning comes slightly earlier. `context-compiler db setup-roles` warns when the app role does not own
  the cc_ tables (the tenant helper functions run with its rights, so row-level security holds only if it does).
- **Provider-cache recovery after a restart: the compile checkpoint (C3 R3).** A restarted proxy now sends the bytes
  it sent before, so the provider's prompt cache survives. The proxy saves, per conversation and item, the compression
  level and kept sentence positions the item was first compiled with, as keyed digests (BLAKE3 keyed with the install's
  checkpoint key); never prompt text, ciphertext or an unkeyed hash of any text. A restored decision is used only if
  recompiling with it reproduces a keyed digest of the bytes sent before (otherwise the item compiles as before and
  `pins_mismatched` counts it), so a fault is a cache miss, never a wrong prefix or another workspace's content. Local
  mode: files in `~/.context-compiler/checkpoint/` (owner-only; key `~/.context-compiler/checkpoint.key`). Shared mode:
  three new tables in the proxy's own database (`cc_checkpoint_conversations`, `cc_checkpoint_pins`,
  `cc_checkpoint_seen`; no RLS policy yet) and **`CC_CHECKPOINT_KEY` (or `CC_CHECKPOINT_KEY_FILE`) is required, the same
  on every replica along with `CC_VAULT_KEY`**; without it the checkpoint is off (`no_key`). On by default in the proxy
  (`CC_PROXY_CHECKPOINT=0` turns it off); off in the library unless `checkpoint=` is passed. Saved off the request path
  every second (or at 2,000 unsaved items) and on shutdown; a crash loses at most about the last second of new items.
  Entries expire 2 h after a conversation's last request (`CC_CHECKPOINT_TTL_S`, 600 to 172,800), with per-conversation,
  per-workspace and file-size caps. Shared reads have a 250 ms deadline (a slow database means a cold start) and the
  connections are opened at startup. An upgrade that changes the compiler re-caches each conversation once. "Recorded
  once" state (resent pieces are not recorded twice) and the guard's view of a conversation also survive a restart;
  `/__cc_shutdown` no longer answers 409 when the checkpoint is healthy and flushed within 2 s (`200` with
  `"checkpoint": "recoverable"`). New: `/__cc_status.checkpoint`, trace step `checkpoint` (telemetry component
  `checkpoint`, datasheet regenerated), `context-compiler checkpoint status|clear` (status counts are unverified: read
  without the key), new crate `cc-checkpoint` (Rust 1.89 or newer), one `Checkpoint` per process. Measured on 60
  recorded conversations with a prefix-cache fake and the real proxy restarted as a subprocess: the history cache read
  after a graceful restart or a crash after idle is 100 % in local and shared mode (baseline without the checkpoint
  40.0 % and 36.7 %). Gaps: guard rules' turn-sticky edits and runaway counters restart; telemetry spans restart; the
  embedded SDK is out of scope; the trace rows' conversation key is still an unkeyed hash; cross-replica freshness for
  items written in the last second and RLS for the new tables are carried to the scale-out slice. Guide:
  [docs/cache-recovery.md](docs/cache-recovery.md).
- **Embedded SDK (C3 R3).** An application can run the proxy's request-path decisions in its own process around the
  `anthropic` and `openai` SDKs (Python: `context_compiler.embedded.Runtime`, `rt.wrap(client)`, `rt.acting_as(...)`;
  Node: `context-compiler/embedded`, `Runtime.fromEnv()`, `rt.wrap(client)`, `rt.actingAs(...)`; `cc_wrap(client,
  runtime=rt)` and `context_compiler.auto` with `CC_RUNTIME=embedded` route through it). Shared mode only; in local mode
  nothing changes. **Off by default per workspace**: an org admin sets the workspace `proxy_or_embedded` (Account >
  Workspaces > Runtime, `PUT /api/account/workspaces/{id}/runtime`, audited), with the bundle lifetime (30 to 300 s,
  default 120) and the largest budget lease (default $2); `proxy_only` makes the SDK refuse every call
  `embedded_not_permitted`. The dashboard serves `/api/runtime/{keys,policy,epoch,lease,records}`: a bundle signed with
  Ed25519 (`CC_RUNTIME_SIGNING_KEY`, written by `context-compiler runtime-key init`; `CC_RUNTIME_SECRETS_DIR`,
  `CC_RUNTIME_ISSUER`; `context-compiler login` pins the keys) that holds only the caller's facts (tool names as
  workspace-salted digests), expires on the monotonic clock and is bound to the presented token(s). A 15 s epoch poll
  carries revocations and every rule, budget, setting and placement change; a held bundle outlives an unreachable
  control plane only until it expires, and nothing is ever forwarded ungoverned. Budgets use signed 60 s leases (10% of
  what remains, at most the workspace cap): an active lease counts as spent, an unsettled one is charged in full at expiry
  and corrected by a settlement within 24 h; the server prices the usage. One lease per held bundle (concurrent first
  calls share one grant; a newer bundle keeps the lease's spend); a lease is settled only once its calls are closed and
  its usage accepted; exhaustion is sticky only once the ledger reaches a blocking limit (a shortfall held by other
  leases is a transient zero lease); usage is still accepted after a placement flip. Records are content-free,
  allow-listed on both ends and bound to the credential; a batch refused outright is dropped and counted without holding
  up others; `close()` drains within about 5 s plus one transport timeout. Principal ids are user names (an email's or
  UPN's `@` is kept); a forged user token never finds a held bundle; provider token endpoints pass only over https to
  the provider's own hosts; guard rule text is stored in NFC; policy and epoch limits are per credential and host. The
  host list (by random host id) is on the Runtime tab. Decisions, refusal codes and client-shaped
  bodies are the proxy's, held to goldens recorded from it and a 26-entry corpus across the proxy, embedded Python and
  embedded Node; new embedded-only codes `policy_unavailable`, `embedded_not_permitted`, `records_backpressure`,
  `runtime_shared_only`, `invalid_bundle`, `invalid_body`, `embedded_behind_proxy`. Python compresses Anthropic requests;
  Node does not. **The application holds its own provider key: it can bypass the SDK, so use the proxy to enforce rules
  against the application's owner.** New tables `cc_workspace_runtime`, `cc_runtime_hosts`, `cc_budget_leases`,
  `cc_runtime_charges`, `cc_runtime_batches`, `cc_runtime_meta` (RLS: the first four workspace-scoped, batches through
  their host); settings `CC_RUNTIME_SIGNING_KEY`, `CC_RUNTIME_SECRETS_DIR`, `CC_RUNTIME_ISSUER`,
  `CC_RUNTIME_ALLOW_LOOPBACK_HTTP`, `CC_URL`, `CC_TOKEN`, `CC_CLIENT_ID`, `CC_CLIENT_SECRET`, `CC_WORKSPACE`,
  `CC_RUNTIME`. Limits: no resent-history moderation memory, guard loop checks or slot queue, prompt scoring or Node
  compression; a registry of about 7,000 names exceeds the 512 KiB bundle limit; the gateway metadata header is not added
  for a registered outbound gateway; OpenAI scanning gaps are shared with the proxy. The proxy (local mode too) now asks
  an OpenAI chat stream for its usage by adding only the `stream_options` bytes; every other request byte is the
  client's. The upload fields are in the data
  sheet. Demo 7 (`demo/c3/embedded_sdk.py`). Guide: [docs/embedded-sdk.md](docs/embedded-sdk.md).
- **Portkey and LiteLLM gateways (C3 R3).** In shared mode CC works with either gateway in both directions.
  *Outbound* (`CC_UPSTREAM` is a registered gateway): the usual decisions run first; then the request goes to the gateway
  with an allow-listed set of gateway headers, CC's request id merged into the gateway's metadata header (for
  reconciliation) and, in `managed` mode, the organization's gateway key from a secret reference (per workspace or a
  default; every client credential header either gateway authenticates from is removed). CC tokens, `X-CC-*` headers and
  CC's provider keys never reach the gateway; a gateway address with no outbound profile is refused
  `503 gateway_not_configured`; a request no CC token identified is refused `401 gateway_identity_required` on a managed
  gateway. `client` mode lets the client's own gateway credentials pass (the CC token travels in `X-CC-Token`). *Inbound*
  (the gateway calls CC as its provider): a new token kind `gateway_key` (the gateway's service principal, 1 to 90 days,
  2 live at most, optional source networks) and three identity modes: `gateway_only`, `user_token` (the person's own CC token
  in `X-CC-User-Token`) and `asserted` (LiteLLM only; an HMAC assertion from `context_compiler.integrations.litellm_gateway`,
  60 s window, nonce single-use per replica). There is no unsigned user header; every ambiguity is refused with a fixed code;
  access is the intersection of person and gateway (chain `[person, gateway]`). A relay (CC → gateway → CC) is recognised by
  a signed hop marker (`cc.config.json` `hop_key`) and charged once; a missing, forged, stale or reused marker is charged.
  Reconciliation (dashboard process, every 15 min over `[last end, now − 10 min)`, rows up to 25 min late caught,
  on demand too): LiteLLM `/spend/logs/v2` and Portkey Log Export, allow-listed fields only, matched by request id, call id
  or fingerprint, verdict `ok` within 1% else `drift` (or `unknown` when the pull failed), classes `gateway_cache_hit`,
  `unpriced`, `model_mismatch`, `token_mismatch`, `price_mismatch`, plus `outside_cc` (managed outbound-only LiteLLM) and
  unmatched counts. Gateway-reported cost never enters a budget, the ledger or a page total; CC budgets and gateway budgets
  are independent. Every shared-mode request now stores a content-free decision record (trace component
  `decision_summary`), byte-identical for the same decisions on the direct, outbound and inbound paths. Account console >
  Gateways (register, keys, workspace keys, config snippets) and Cost > Reconciliation. New tables `cc_gateways`,
  `cc_gateway_workspace_keys`, `cc_gateway_keys`, `cc_request_gateways`, `cc_gateway_costs`, `cc_gateway_reconciliations`
  (RLS: the workspace keys are workspace-scoped, the rest org-scoped; the last three kept 90 days); one outbound gateway per
  install; settings `CC_GW_SECRET_<NAME>`, `CC_GATEWAY_SECRETS_DIR`, `CC_GATEWAY_ALLOWED_HOSTS`,
  `CC_GATEWAY_ALLOW_LOOPBACK_HTTP`. Limits: one trust domain per install (the Account routes are install-wide); a nonce or
  hop marker is single-use per replica, not across replicas; when a gateway falls back to another model CC charges the
  requested model (reported as `model_mismatch`; the served model is carried to R4 FinOps); Portkey rows are never
  `outside_cc` and its counting exports stay as drafts in the Portkey account; `CC_GATEWAY_ALLOWED_HOSTS` must include
  Portkey's download host. Demo 6 (`demo/c3/gateway_integration.py`). Setup and limits in
  [docs/gateways.md](docs/gateways.md). **Verified against fakes of LiteLLM and Portkey only, not against real gateways;
  the LiteLLM hook in particular is untested against a real LiteLLM.**
- **A2A gateway (C3 R4).** The proxy serves remote A2A 1.0 agents (JSON-RPC over HTTP, SSE streaming) at
  `/a2a/<workspace>/<agent>` in shared mode, with the republished card at `.../.well-known/agent-card.json` and push
  webhooks at `/a2a-push/<config id>` (local mode: 404 `a2a_gateway_shared_only`). New crate `cc-a2a` (protocol, ids,
  parts, content, card digest and republish, push URL and address rules), `cc-catalog` contract 7 (`agent_decide`,
  `namespace_read_for`, `chain_decide`) and `cc-identity` contract 5 (tickets, delegation assertion, card signature),
  bound to Python and Node. Every link of the caller's chain needs `read` on the agent's asset in a bound workspace;
  depth is capped per agent (1 to 7, default 3; at most 8 links) and cycles are refused. Delegation tickets
  (`cca2a_…`, stored as SHA-256) carry the chain hop to hop and count only with the audience agent's own credential, on
  the A2A gateway, the MCP gateway, the LLM proxy and the runtime policy route; every `X-CC-*` header is stripped from
  what the proxy forwards. An optional signed assertion (`X-CC-Delegation-Assertion`, EdDSA, pairwise subject ids) tells
  the remote agent whom the call is for; the public key is at `/.well-known/cc-a2a-jwks.json`. A changed card digest
  quarantines the agent on every replica until it is approved again. Gateway task and context ids are bound to the
  caller. Content in both directions passes the secret guard and moderation, and sealed handoff packages are imported
  by the governor with shared replay protection. Per-task budgets (messages, bytes, wall time, LLM spend through the
  Guard's per-run rule), per-caller rate and open-task limits are shared across replicas, and the task is a child run
  of the caller's run (`X-CC-Run`; LLM replies carry `x-cc-run-id` in shared mode). Push goes through a CC relay that is
  off until `CC_A2A_PUBLIC_URL`, `CC_A2A_PUSH_ALLOWED_HOSTS` and `CC_ENCRYPTION_KEY` are set: caller credentials are
  sealed, every delivery re-decides the stored chain, and connections go only to pinned public addresses with no
  redirects. Records: `cc_tool_access_decisions` phases `a2a_card` and `a2a_call` (the phase CHECK is migrated again);
  new tables `cc_a2a_agents`, `cc_a2a_cards`, `cc_a2a_tasks`, `cc_a2a_contexts`, `cc_a2a_tickets`,
  `cc_a2a_push_configs` (RLS: the last four workspace-scoped, the first two org-scoped); `cc_single_use` takes the kind
  `handoff`; snapshot kind `a2a`. The default guardrail preset now treats A2A answers as an indirect-injection source.
  Account console > Agents > A2A gateway (register, probe, review the card diff, approve the digest, enable the agent
  as a caller) and the workspace Agents page. Settings `CC_A2A_PUBLIC_URL`, `CC_A2A_ALLOWED_HOSTS`,
  `CC_A2A_SECRETS_DIR`, `CC_A2A_ALLOWED_ORIGINS`, `CC_A2A_FILE_URL_HOSTS`, `CC_A2A_PUSH_ALLOWED_HOSTS`,
  `CC_A2A_SIGNING_KEY`, `CC_A2A_PAIRWISE_KEY`, `CC_A2A_ISSUER`. Limits: a secret split across two push webhooks is
  caught only within each payload; the push queue is in memory per replica (1,024, oldest dropped, lost on restart);
  the open-task limit is per (workspace, agent, origin); a refused message counts toward its task budget; re-enabling
  an agent returns it to `pending`; the dashboard needs the proxy's `CC_A2A_*` probe settings; with `on_secrets=block`
  a push payload holding a secret is dropped (`push_secret_blocked`); push configs stored before this release are never
  delivered; the A2A keys are not yet in the replicas' fingerprint check; the 64 KiB gate decision is about 1.8 ms
  p95 (scan-bound). OBO token exchange is a separate R4 identity track. Setup and limits in
  [docs/a2a-gateway.md](docs/a2a-gateway.md). Tested against a fake A2A agent only; demo 2 is not built yet.
- **MCP gateway (C3 R3).** The proxy serves remote MCP servers (Streamable HTTP) at `/mcp/<workspace>/<server>` in
  shared mode. A tool is listed and callable only if the existing tool-access decision allows `mcp__<server>__<tool>`
  for the caller's chain (Rust, `cc-catalog` contract 6, `mcp_gate`); a refused call is answered with a JSON-RPC error
  and never sent upstream. Upstream credentials are references (`env:CC_MCP_SECRET_<NAME>` or `file:` inside
  `CC_MCP_SECRETS_DIR`); the CC token never reaches the server. A digest over every tool and prompt definition and the
  server's instructions is approved by an org admin; a different digest quarantines the server on every replica
  (`server_pending` / `server_quarantined`), bounded by `probe_ttl_s` (15 to 3600 s, default 60) or at once on a
  `list_changed` notification; after a re-approval every replica probes again on its next request. In shared mode the
  LLM tool policy also reads `cc_mcp_servers` (a failed read: `503 tool_policy_unavailable`); a session closed on one
  replica stays usable on another for up to 30 s; the gateway is one trust domain per install (a multi-organization
  install is not supported yet: any org admin could edit or approve any gateway row). Resources and prompts only when the whole server is allowed; sampling, elicitation and
  roots are removed and server requests dropped; sessions are hashed, bound to the caller and shared by all replicas.
  Decisions are `mcp_list` / `mcp_call` rows in `cc_tool_access_decisions`, content-free, linked to a run only when the
  run header names a run of the caller's workspace. New tables `cc_mcp_servers`, `cc_mcp_snapshots`, `cc_mcp_sessions`
  (RLS: the sessions are workspace-scoped, the other two org-scoped). On upgrade the `phase` CHECK of
  `cc_tool_access_decisions` is dropped and re-added (ACCESS EXCLUSIVE, 5 s `lock_timeout`). Account console >
  Tools > MCP gateway (register, probe, review, approve) and the workspace Tools page (URL, `claude mcp add`).
  Settings `CC_MCP_SECRETS_DIR`, `CC_MCP_ALLOWED_HOSTS`, `CC_MCP_ALLOWED_ORIGINS`, `CC_MCP_MAX_STREAM_S`. Limits: approval
  is org-admin only today (the role ceiling caps `manage`); internal-network (private, shared, unique-local,
  link-local) servers and stdio are unsupported; JSON-RPC batches are refused; a silent change can go unnoticed up to
  `probe_ttl_s`; schema numbers beyond 64-bit float precision are hashed as floats; on multi-organization installs the
  Account routes are install-wide. Demo 3 (`demo/c3/mcp_permissions.py`). Setup and limits in
  [docs/mcp-gateway.md](docs/mcp-gateway.md). Not yet exercised against a real remote MCP server.
- **Asset-scoped grants (C3 R3, cc-catalog contract 5).** A grant can name one asset: it opens that asset (its page,
  its row in the schema's asset list, search) and, on a tool registration, that one tool in the proxy gate and the
  dashboard alike, with every schema check kept (membership, binding, role and binding caps, every chain link). It
  never widens a schema, catalog or organization decision; the schema and catalog show by name only. Org admins set
  them with the existing grant routes (an `asset_...` scope); the Databricks mirror's per-object `read` grants now
  take effect. Deleting an asset deletes its grants. Python and Node bindings and wrappers speak contract 5
  (`asset_decide`, `assets_visible`). See [docs/security.md](docs/security.md#asset-grants-shared-mode).
- **Databricks Unity Catalog mirror (C3 R3).** Connectors (Account console > Connectors) mirror a workspace's Unity
  Catalog schemas, tables, views, volumes, functions and registered models into a read-only catalog, with owners,
  comments, tags as labels and grants of principals matched by identity-provider object id (only `browse` and
  `read`, translated in Rust, never `manage`); OAuth machine-to-machine with a secret reference, scheduled and
  on-demand syncs, run history, unmatched-principal reasons, and fail-closed `stale`/`error` states. New tables
  `cc_connectors`, `cc_connector_nodes`, `cc_node_labels`, `cc_connector_unmatched`, `cc_connector_runs`; no existing
  table altered. The schema-level `browse` shows a schema; each per-object `read` is an asset-scoped grant that
  opens exactly that object and shows its schema by name only. Mirrored functions are `dataset` assets
  labelled `uc:function`, never LLM tools. Optional `CC_CONNECTOR_ALLOWED_HOSTS` pins connector hosts. Setup and a
  live check list in [docs/connectors.md](docs/connectors.md). Not yet exercised against a real Databricks
  workspace.
- **Identity (C3 R3).** Single sign-on over OpenID Connect (Entra, Okta, Google: authorization code with PKCE,
  RS256 ID-token validation in Rust, just-in-time accounts keyed by `oid`/`sub`); SCIM 2.0 provisioning of users and
  groups at `/scim/v2` with a bearer token; group mappings to workspace roles and organization roles; break-glass
  admin accounts (SSO cannot be enabled without one; the last one cannot be removed while SSO is on); service
  principals (`POST /oauth/token`, `client_credentials`, 15-minute workspace tokens, at most 20 live per workspace);
  `context-compiler login` (OAuth device flow, writes `~/.claude/settings.json`); an Identity page in the Account
  console. New tables `cc_idp_settings`, `cc_group_mappings`, `cc_org_role_mappings`, `cc_scim_tokens`,
  `cc_idp_user_attrs`, `cc_service_credentials`, `cc_device_codes`, `cc_break_glass`, `cc_sso_accounts`; no existing
  table altered. Setup and a live check list in [docs/identity.md](docs/identity.md). Not yet exercised against a real
  Entra tenant.
- **Row-level security on the project tables.** `cc_projects`, `cc_project_members`, `cc_project_bindings` and `cc_run_projects` join the Postgres RLS backstop (`rls.py`), now 17 workspace-scoped tables. Contract 4 `prj_enter` / `prj_decide` take an optional `within` workspace (a project of another workspace is `unknown_project`, org admins included).
- **Projects and conversations (C3 v3 scopes part 1).** Personal and team projects, `X-CC-Project` / `X-CC-Conversation`, catalog contract 4, run attribution to project and conversation.
- **Namespaces for shared installs (C3 R1).** `CC_INSTALL_MODE=shared` (the default off loopback): Organization >
  Catalog > Namespace with immutable ids, grants (`browse`, `read`, `content`, `manage`) capped by the role, decided
  in Rust (`crates/cc-catalog`). The Runs list and every run route are scoped; a run in another namespace reads as
  missing; org-wide views are admin-only. Runs recorded before are in Legacy / Unassigned until an admin assigns them.
- **App shell.** Dashboard, Catalog and Admin areas; a scope selector with an active-scope indicator; breadcrumbs;
  search over pages, catalogs and namespaces. Every existing page keeps its URL.
- **Catalog explorer** (read-only) and an **Admin** skeleton: users and roles, namespaces, grants with an
  effective-permission check, budgets, audit; assign runs to a namespace and rename catalogs and namespaces.
- **Demos** `demo/c3/department_isolation.py` and `demo/c3/attachment_reuse.py` (the second needs the attachments
  work).
- **Workspaces (C3 R2 slice 1).** In shared mode the organization holds workspaces: each has members (users and
  groups, `user` or `admin`), catalogs bound to it (read-write or read-only) and a runs schema. Every workspace page
  lives under `/w/<workspace>/` (API: `X-CC-Workspace` header or `/api/w/<workspace>/...`); a top-bar switcher lists
  my workspaces. Access is decided in Rust (`cc-catalog` contract 2: principals, groups, the delegation chain,
  membership, binding and grant layers). The R1 install migrates to one `Default` workspace bound to every existing
  catalog, with every existing user as a member; local mode is unchanged (no switcher, no sign-in, same URLs).
- **Account console** (`/account/`, org admins): workspaces and their bindings, users, groups, catalogs, every token,
  org settings (unattributed requests, client provider keys, token lifetimes, the proxy's public URL) and audit.
- **Workspace access tokens.** `ccwt_<id>_<secret>` (256-bit secret, stored as SHA-256, shown once, always expiring,
  at most 20 active per person per workspace) created on the workspace's Tokens page, with ready snippets for Claude
  Code, Claude Code on a subscription login, Python and Node that contain the token and the proxy URL and never a
  provider key. The proxy reads the token from `x-api-key`, `Authorization: Bearer` or `X-CC-Token`, removes it,
  injects the provider key from its own configuration and records every run with its workspace and principal
  (`cc_run_workspaces`); a subagent follows its root.
- **Demo** `demo/c3/workspace_isolation.py`: two teams on one install see 0 of each other's rows on every
  workspace-scoped route, and a foreign run, token or workspace id answers exactly like a missing one.
- **Tool filtering on LLM calls (C3 R2 slice 2).** In shared mode an org admin registers tools (exact name) and MCP
  servers (every `mcp__<server>__*` tool) as assets in a schema (Account console > Tools, or `POST
  /api/account/tools`); a registered tool is usable only by principals with `read` on its schema in a workspace
  bound to its catalog (`cc-catalog` contract 3: `tool_filter`, `server_filter`). The proxy removes every other
  tool from `tools` / `functions` / `mcp_servers` before the provider sees the request (permitted entries keep their
  bytes and order), refuses a `tool_choice` that forces a withheld tool (403 `tool_not_permitted`) and replaces any
  call to a withheld tool in a reply or stream with a text notice, correcting the stop reason (Anthropic, OpenAI
  Chat incl. legacy `functions`, OpenAI Responses; server-side and MCP tool calls too). Unregistered tools are
  allowed and counted by default; the org policy `unregistered_tools = withhold` makes the registry an allow-list.
  Every withheld or refused tool is a content-free decision row; the workspace Tools page and Account console show
  verdicts, counts and what to register; the Run page shows `tool_filter` and `tool_withhold` steps.
- **Demo** `demo/c3/tool_filtering.py`: Finance and Support over two proxy replicas and a fake upstream; granted
  tools pass, withheld tools never reach the provider or the client, a revoke holds on both replicas.
- **Catalog Explorer on the design system (C3 R2 slice 3).** One explorer for local (`/catalog`) and shared mode
  (`/w/<workspace>/explore`): an accessible tree (`role=tree`, keyboard navigation) of catalogs, schemas and, under an
  expanded schema, its assets, with a filter over loaded names; a page per organization, catalog, schema and **asset**
  with tabs in the URL (`…/<id>/<tab>`; every existing URL and redirect still renders). Asset pages show the kind,
  description, schema, who registered it, my access and its reason, and for a `tool` / `mcp_server` in a workspace
  slice 2's verdict and 7-day usage. **Search** over asset names and descriptions in the schemas I can read
  (`GET /api/catalog/search`, 2-64 characters, optional kind). A **Permissions** tab (with `manage` on the node) lists
  every grant on the node and its ancestors, with where each is held (`GET /api/catalog/nodes/<id>/grants`). Org
  admins create catalogs (bound to the current workspace), schemas and assets from the explorer through the existing
  routes; tools and MCP servers through slice 2's acknowledged registration. New read route
  `GET /api/catalog/assets/<asset_id>`; one 404 answer for a missing, foreign, unbound or browse-only asset. Asset
  kinds `context_pack` and `a2ui_catalog` (registrations only). Every decision is an existing `cc-catalog` op; no DDL.
- **Console walkthrough.** A browser walkthrough visits every Account console page and tab, every workspace page,
  every explorer page kind and tab and R1's `/admin/*` with 0 console errors (programme 16.18).
- **Node bindings.** The `cc-node` addon (one addon, file name kept) binds `cc-catalog` contracts 1-3 (snapshot
  build as a Promise, tokens, the failure limiter, `ToolGate`), `cc-handoff-gov` (`HandoffGovernor`) and
  `cc-telemetry` (`TelemetryGuard`, `DecisionTracker`). Entry points `context-compiler/catalog`,
  `context-compiler/handoff` (`loadHandoff`, `HandoffGovernance`) and `context-compiler/telemetry`
  (`loadTelemetry`, `ExportGuard`, `loadOrCreateKey`), with types. Every conformance case and fixture of the three
  crates runs on Rust, Python and Node; `scripts/check_parity.py` allows no gaps.
- **CI and release workflows (R1.5).** `.github/workflows/ci.yml` runs every suite on push and pull request
  (version drift and parity, Rust clippy and tests, Python with Postgres, browser tests and the C3 demos, Node and
  WASM conformance, the dashboard and its committed bundle), each job with a timeout. `.github/workflows/release.yml`
  runs on a `v*` tag: the tag must equal the application version, then every suite, wheels for Linux, macOS and
  Windows, the sdist, the dashboard bundle, SBOMs and `SHA256SUMS`.
- **Org cost page (C3 R2 slice 4).** Account console > Cost (`/account/cost`, org admins): for this month or the last
  7, 30 or 90 days, each workspace's spend, budget use and badge, forecast, provider cache savings and CC compression
  savings (shown apart), requests and blocked requests, an unattributed row and a daily chart; per workspace, spend by
  person, model and day and the ledger vs usage reconciliation. Every figure is `cc_rules::spend` over `cc_llm_usage`,
  so a workspace's spend equals its Overview's to the micro-dollar. API `GET /api/account/cost[/<workspace>]`.
- **Workspace budgets.** One monthly USD budget per workspace (UTC month), set by org admins (Account > Cost >
  Budgets, `PUT` / `DELETE /api/account/budgets/<workspace>`): limit, `warn_pct` (default 80) and `enforce` (`warn`
  by default, `block` opt-in). The proxy checks it after the tool filter and before any other work, and charges each
  reply's usage. A warning never changes bytes (one guard event per replica per month, live toast, the Budget tile on
  the workspace Overview, `GET /api/w/<workspace>/budget` for members); a blocking budget answers 400
  `budget_exhausted` with `x-should-retry: false` in the client's shape. Every decision is `cc-rules` `budget.rs`
  (`BudgetBook`; fixtures B01-B19 on Rust, Python and Node; Python `CORE_API` + 1, Node `BudgetBook` and `budget*`
  functions in `scripts/check_parity.py`).
- **Shared spend counter.** Each proxy replica flushes its spend to its own `cc_budget_ledger` row and reads every
  row back every 0.9 s, so a budget reached on one replica is refused on all of them within about 2 s and a budget
  change applies within about 2 s; `/__cc_status.budgets` shows the sync. New tables `cc_workspace_budgets`,
  `cc_cost_settings`, `cc_budget_ledger`, `cc_budget_events` (additive; ledger kept at least 400 days).
- **R2 pilot demo** `demo/c3/pilot.py`: Finance, Support and Research on two proxy replicas; governed tools, a budget
  warned and then enforced on both replicas within 2 s, the others unaffected, measured savings checked against their
  sources, content-free records; ends with `PASS: R2 pilot ready`. The R2 evidence list is
  `docs/pilot-readiness.md`.
- **Framework middleware (C3 R5).** One documented call per agent framework puts the embedded SDK around every model call
  the framework makes and adds a check at the moment each tool runs, in Python and Node: LangChain v1 and LangGraph
  (`GovernedMiddleware` / `govern_chat_model` / `governed_tool_node`; `governedMiddleware` / `governChatModel` /
  `governTools`), the OpenAI Agents SDK (`govern_agent`, `cc_runner`; `governAgent`, `ccRunner`), the Claude Agent SDK
  (`governed_query`, `GovernedClaudeSDKClient`, `govern_options`; `governedQuery`, `governOptions`), the Vercel AI SDK
  (`governedAnthropic`, `governedOpenAI`, `governedModel`, `governTools`; Node only) and Strands Agents (`govern_agent`,
  `govern_multi_agent`; Python only). Model calls are governed through the framework's own provider client; the Claude
  Code CLI's calls go through a new loopback relay in the application's process (`127.0.0.1`, capability path, `Host`
  check) with a usage comparison that detects a CLI sent around it. Tools are checked by the framework's own hook at
  execution time against the bundle held then (new `rt.tool_call` / `rt.toolCall`, record `direction: execute`, stored in
  `cc_tool_access_decisions` with `phase = 'execute'`); a refused tool gives the model an error result naming the code and
  the run continues (`on_tool_refused="raise"` raises). One framework invocation is one run (`acting_as(run=)`), the
  conversation is a keyed digest of the framework's thread id computed in Rust (`rt.conversation_id`), and a person bound
  to a client is never silently lost (`require_acting`, refused `acting_required`). New codes `model_ungoverned`,
  `unsupported_client`, `unsupported_framework_version`, `ungoverned_calls_detected`, `acting_required`; `rt.governed_http` and
  `rt.fetch`; `Runtime.wrap({ nonRetryable })` (Node). The run guard's turn counts, cost totals and loop windows now live
  in the runtime and survive bundle refreshes. Packaging: optional extras `embedded-langchain`, `embedded-openai-agents`,
  `embedded-claude-agent`, `embedded-strands` and optional npm peer dependencies; no new dependency for the base install.
  Supported versions (latest at planning 2026-10-24 and back to the minimums in `embedded_frameworks.SUPPORTED`):
  `langchain` 1.4.4, `openai-agents` 0.22.1, `claude-agent-sdk` 0.2.100, `strands-agents` 1.58.0, `ai` 7.0.0 and the
  Node minimums in the guide; outside the window an attach warns and structural checks still decide. A cross-framework
  corpus (coverage, parity with `rt.wrap`, tool execution, identity, streams, records, overhead; with switches that make
  the gates fail) and a demo (`demo/c3/framework_middleware.py`) are the evidence. **Limits:** the OpenAI Responses API
  and Bedrock, Vertex, Gemini, Ollama and LiteLLM models are refused, not governed; `ai` 6 is unsupported; what an allowed
  tool does, handoff execution in the OpenAI Agents SDK and a CLI redirected around the relay by settings (detected, not
  prevented) are outside it; the relay hop and Node tool-check latency were measured on Windows only and miss the planned
  bounds there (the strict check runs off Windows or with `CC_FW_G7_STRICT=1`); the compat matrix CI job ships as
  `docs/handoff/c3-r5-middleware/ci-frameworks.patch` because the push token lacks the `workflow` scope. The application
  holds its own provider key: use the proxy to enforce against its owner. Guide:
  [docs/framework-middleware.md](docs/framework-middleware.md).

### Changed
- **One conversation from its first request.** The proxy's conversation key no longer includes a content block's
  `cache_control`. Claude Code puts the cache breakpoint on the last message, which in a conversation's first request
  is the first message, so request 1 used to get a key of its own: a second run, guard session, checkpoint and
  record-once scope per conversation, and request 1's items compiled again under the second key (a prefix break
  between requests 1 and 2 when the level changed). Keys of requests without an annotation on the first message are
  unchanged; a conversation whose first request was seen before the upgrade keeps its old key for requests 2+, so only
  a request-1 key recorded before the upgrade is never matched again (that conversation starts once more).
- **Compiled results are kept per workspace (shared mode).** The proxy's reuse scope now includes the workspace, so two
  workspaces sending the same text share no cached result (which also closes a hit-timing side channel), and the
  "already compressed" shortcut is off when a workspace is set. In shared mode an item that another workspace or
  conversation had passed through unchanged is now compiled in its own scope, so its bytes can differ from the previous
  release (once). The local proxy changes the same way, once: with the compile checkpoint on (its default) the shortcut is
  off too, so an item another conversation passed through unchanged is compiled in its own conversation's scope.
  Library users without `checkpoint=` are byte-identical.
- **OpenAI chat streams are charged to budgets.** The proxy now asks the provider for usage (`stream_options.include_usage`)
  on a stream that did not ask for it, in local mode too, and removes the usage-only chunk unless the client asked for it
  (a verified inbound gateway gets it, to reconcile). The limit "OpenAI streams without `include_usage` are not charged"
  no longer applies; batch results are still not charged.
- **The secret guard and PII redaction run in Rust** (`cc_safety::secret_guard`), byte-identical to the Python versions
  they replace (the proxy's goldens and guard tests hold them), so the proxy and the embedded SDK share one
  implementation. In shared mode the proxy refuses to start with a native core that lacks them; in local mode a stale core
  starts and fails strict on secrets per request (`/__cc_status.secret_guard`).
- **Catalog Explorer, "Your access" in a workspace** now follows the binding cap: in a catalog bound read-only it
  shows at most `content` (no `manage`), with the reason (Rust's `ws_decide`); before, the explorer ignored the
  binding. Local mode answers are unchanged.

### Security
- A request whose secret-guard match of more than 80 bytes split a multibyte character made the guard panic, and the
  request was forwarded unscanned (secrets included). Fixed with the Rust port; block-marker rule order is deterministic.
- With content storage off (the default) online CBE evaluations no longer store words from the prompt or reply
  (relevancy concepts, hallucination entities, tool findings): `cc_cbe_evaluations.breakdown` keeps scores, counts,
  flags and labels (`cc_observe::cbe::content_free_breakdown`). Present since online CBE; rows written before keep
  their text. Run titles and the turn prompt preview stay as documented (redacted prompt text).
- In shared mode the proxy refuses a request without a workspace token (401 `credential_required`) unless an org
  admin sets unattributed requests to `flag`. A wrong, revoked or expired token, a disabled owner, a removed member or
  an archived workspace is refused; a presented token is never ignored or forwarded. Unknown token and wrong secret
  answer the same code (`invalid_credential`) after the same work.
- Revocation is acknowledged: revoking a token, removing a member, disabling a user or archiving a workspace bumps an
  epoch and notifies every proxy replica in the same transaction; the call returns `pending: 0` once every live
  replica has cleared its cache, and the next request is refused on all of them. A replica whose listener is not
  healthy does not use its cache; with the database unreachable and no usable cache the proxy answers 503
  (`attribution_unavailable`), never forwards unattributed.
- A token secret never reaches the provider, the proxy log, trace rows, audit rows or any database column other than
  its hash; only the token id or prefix is recorded.
- A token is created only for someone the token check would admit at use: an org admin who is not a member of a
  workspace cannot hold a token in it (403 `not_a_member`). Org admins still manage every workspace.
- A user created after the migration is not added to `Default` automatically; an admin adds them to workspaces.
  Disabling or deleting a user withdraws the principal first; if that fails, the call fails and nothing changes, so
  a user is never shown disabled while their tokens still work.
- More than 20 failed credentials per minute from one address get 429 `too_many_auth_failures`.
- Tool filtering fails closed. With no usable policy snapshot or principal facts, a request with tool fields is 503
  `tool_policy_unavailable`; a reply the gate cannot check is 502 `tool_gate_error`, never forwarded. While filtering
  is in force (a registered tool, or policy `withhold`), the proxy refuses what it cannot filter: an encoded
  (`Content-Encoding`) request body, a malformed or duplicated tool field and more than 4,096 tool entries (400
  `invalid_tools`); batch endpoints, any other path with a tool field and a filtered path spelled so an upstream may
  normalise it elsewhere (403 `tool_filtering_unsupported_path`). Chunked request bodies are decoded before the
  gate; the proxy always asks the provider for an unencoded reply. An unattributed (flagged) request uses no grants.
- Registering or unregistering a tool, revoking or lowering a grant, and setting the policy to `withhold` are
  acknowledged like a token revoke: the next request after `pending: 0` is filtered on every replica.
- Workspace budgets fail open by default, as cost rules (`cost_rules_fail = open`): when a replica cannot read the
  shared counters for more than 5 s it forwards and records `budget_unknown`; the org switch `closed` answers 503
  `budget_unavailable` instead. Known exhaustion is sticky in both modes: a workspace whose known spend reached a
  blocking limit stays blocked for the rest of the month while the counters fail, after a book rebuild, before a
  replica's first load and for a time that is not a finite number; only raising the limit above the spend lifts it.
  Budgets never loosen access, tool filtering or floors, which keep failing closed.
- Only org admins set budgets and the fail switch; every change is an audit row with old and new values. Refusal
  messages are built in Rust from ids and numbers; budget records, events and ledger rows hold no request content.
- 13 workspace-scoped tables (`cc_runs`, `cc_spans`, the budget and tool-access tables, telemetry, annotations,
  prompt usage, attachment and tool-decision events — the full list is in `docs/trust-boundaries.md`) now carry
  Postgres Row-Level Security as a second, independent check alongside the dashboard's own application-level
  workspace scoping: a dashboard route that forgets its own filter still shows nothing outside the signed-in
  principal's visible workspaces. Purely additive — a connection that never sets a session scope (every script,
  test, demo, the proxy's own writer, a local-mode install, an org-wide view) is unaffected. Writes are never
  restricted. Left application-level only, by design: hash-keyed prompt tables shared legitimately across
  workspaces, two organization-wide settings tables, and one table with no reliable workspace linkage.

### Known limitations
- Runs made with a workspace token are attributed to its workspace automatically; other runs are assigned to
  namespaces by an admin (Admin > Namespaces > Assign runs). SDKs and workload identity assign them later.
- The failure limiter counts per proxy replica (20 per minute per address on each); a shared limiter arrives in R3.
- Tool grants are per schema (or catalog), or per registration with an asset-scoped grant (`read` or more on the
  tool's asset lets that principal use that one tool; every link of a chain needs it). Tool names are case-sensitive
  exact keys; a client that renames a tool, or runs a tool on its own rather than through the model, is outside the
  gate. Tool calls already in the conversation history are not edited. Batch endpoints are refused while tool
  filtering is in force. A legacy
  `mcp_server` asset whose name breaks the naming rule governs nothing (listed as skipped in Account > Tools).
- Catalog Explorer: assets have no versions until R5 (the asset id is the stable reference); an asset takes its
  schema's access, plus any asset-scoped grant on it (shared mode, inside a workspace; local mode has none); search
  is a substring match on asset name and description (no full-text or ranking beyond exact name first, at most 50
  hits); non-tool assets cannot be edited or deleted from the explorer yet.
- Release wheels: `cc-python` uses PyO3 0.22, which supports Python up to 3.13. Linux wheels name 3.9-3.13; the macOS
  and Windows jobs use `--find-interpreter` and may pick up a 3.14 interpreter on the runner, which would fail the
  build. Pin the interpreters there (or move to a PyO3 that supports 3.14) before the first tagged release.
- Limits stated honestly (programme D8): a team that calls a provider directly with its own key bypasses CC (keep
  keys in CC and add an egress firewall); Claude Code on a subscription login sends its own bearer, which is passed
  through, and is attributed only through `X-CC-Token` in managed settings (otherwise refused, or flagged
  `unattributed` when the org allows it); local stdio MCP servers run on the developer's machine.
- In a workspace, Overview and the Guard events and summary are filtered to that workspace; traces, the live stream
  and the other org-wide views stay admin-only in shared mode until each is scoped.
- R1 schema budgets (`cc_namespace_budgets`) are shown, not enforced; workspace budgets (below) are enforced.
- Workspace budgets: one per workspace, USD, the UTC calendar month only (no per-person, per-schema, daily or org
  budgets; no rollover). The ledger starts at the upgrade: spend before it is on the cost pages but not in the
  budget counter. A blocking budget can be overshot by the cost of requests in flight plus 2 s of traffic on the
  other replicas (admission is by spend already charged, not by a request's estimated cost; a stream is never cut).
  Spend reaches the other replicas within 1.8 s plus each replica's tick duration, so the 2 s holds only on a fast
  database (ticks under 0.1 s). A replica whose flushes keep failing does not make the others stale: they admit on a
  view without its unflushed spend, which that replica still counts itself. The flush is additive, so a lost commit
  acknowledgement over-counts by up to one tick (shown by the reconciliation). A stopped replica loses at most its
  last tick of deltas from the ledger (pages read usage rows and are unaffected).
- Not charged to budgets: batch results (the batch request is checked, its results are not charged). OpenAI streams that
  do not ask for usage are now charged: see Changed. A model with no price is shown at $0 on the
  cost pages (flagged as unpriced) but charged at the price table's default in budgets, so a page's budget status can
  read lower than the proxy's while unpriced models are in use.
- Prompt scoring (opt-in, `"prompt_scoring"` in `cc.config.json`) stores the system, domain and user prompt text in
  `cc_prompt_versions` with secrets redacted, even with content storage off.
- Cost and budgets are not reconciled with a gateway or the provider's invoice (R3); no Redis counter or k = 3
  scaling test yet (R3).
- One organization per install. Postgres row-level security is not on yet (R3); scoping is enforced in the API.

### Fixed
- Over-budget search output (grep lines with no sentence ends) is selected down to its budget: lines are the units when a text has no sentence boundaries. Folded diffs split a hunk at each dropped stretch of context and rewrite the `@@` start lines and counts, so the result is a valid unified diff.
- `path:line: text` search output (grep, ripgrep) is typed code, not YAML. No pass turns non-blank text into blank text any more: a pass that returns blank output keeps its input.
- `context_compiler.auto` in local mode passed options the interceptor does not take (`shorthand`, `delta`,
  `semantic_cache`, ...), so the first `Anthropic()` or `OpenAI()` raised `TypeError`. A messages request refused by the tool
  filter or the budget before compression is now linked to its run in the trace.


## [0.2.0-alpha.1] - 2026-10-18

First versioned prerelease. Everything below is merged and tested on this machine (Windows 11, Python 3.12); it is
not yet run by anyone else. "Alpha" means: interfaces can still change, and a shared install is not yet isolated
per team (see Known limitations).

### Added
- **Version everywhere.** One version from the root `Cargo.toml`; `scripts/check_versions.py` checks (and `--set`
  writes) every other place. The version, the build commit and the native-core version appear in
  `/__cc_status.version`, `GET /api/version`, the dashboard footer, `cc-dashboard --version` and
  `context-compiler --version`. A Python package that loads a core built as another version logs an error and
  prints one banner; with `CC_CORE_STRICT=1` (the test suite) the import fails.
- **Stale core detection.** At import the package compares the loaded core's source digest with the tree on disk;
  a stale core shows `core_build.status = "stale"` in `/__cc_status` and fails the test suite.
- **Release artifacts.** `scripts/release_artifacts.py` writes `SHA256SUMS` and CycloneDX SBOMs (Rust from
  `Cargo.lock`, Node through `npm sbom`, Python through the optional `cyclonedx-py`).
- **Guard rules.** The runaway guard and the Rust rule engine (`cc-rules`): spend, turn, loop and rate rules with
  warn, throttle, block, notify and shadow, the same outcome from Rust, Python, Node and WASM, and a rule builder on
  the Guard page.
- **Governed telemetry.** OpenTelemetry export through a Rust field catalog and export guard (`cc-telemetry`):
  allowlisted fields, levels, keyed pseudonyms, a data sheet (`context-compiler telemetry datasheet`). Tool decisions
  (rejected, interrupted, repeated tool calls) recorded by default.
- **Governed handoffs (M1).** Sealed context packages between agents (`cc-handoff-gov`): integrity, expiry,
  project, recipient, replay and blocked-set checks; org > project > client precedence; redaction; content-free
  decision records stored in Postgres.
- **Response restore and moderation.** The PII vault is on by default with a local key file; tokens are restored in
  reply text and `tool_use` input, streamed and not. Content moderation in 9 categories as `builtin.moderation.*`
  guard rules (warn, redact or block), configurable on the Guard page. A blocking category redacts matches found
  only in tool content (tool results, earlier tool inputs) instead of halting the session, and the model is told;
  typed text and replies still block.
- **Attachment observation.** Images, PDFs and documents in requests and Files API uploads are recorded
  content-free (descriptors, digests, token estimates with provenance) in `cc_attachment_events`, with an
  attachment summary route on the dashboard.
- **Warn repeat.** A guard rule's `repeat` setting (crossing with doubling or +N, per turn, every request); the
  built-in spend warnings default to crossing/double; the Guard page has a Repeat control; a run's Guard strip shows
  the next warning.
- **Pipeline graph and wiring.** A box for every proxy stage with "ran X of N, acted Y", errors apart, sub-stages,
  and a Recording group; an auto-cache breakpoint planner (advisory by default, apply on request, off for Claude Code).
- **Runs.** Real run titles (wrapper blocks skipped), prompt origin with a filter and badge, active sessions, a
  Warnings & guard drill-down, timeline order, `--fix-titles` backfill.
- **Run Context tab.** Rebuilt: distinct pieces, per-request fill, compactions, duplicates, stale tool results, LLM
  tokens and Context Compiler content never mixed.

### Changed
- **Security hardening (S1-S8).** Every dashboard route declares a permission and anything undeclared is refused;
  separate `content`, `restore` and `audit` permissions; no default `admin/admin` (a generated first password on
  loopback, required credentials off loopback); every audit row names its actor; the proxy stores no content and
  writes no debug log unless asked (`CC_PROXY_STORE_CONTENT`, `CC_PROXY_DEBUG_LOG`); stored content is redacted
  through one Rust gate; `/api/push` needs a token off loopback.
- **Token kinds.** The four LLM token kinds (input, cache read, cache write, output) are shown apart on every page;
  Context Compiler content sizes and the one compression dollar estimate have their own labels; real context
  windows; OpenAI usage parsed.
- **Cost truth.** Run figures come from usage rows, the timeline lists every turn, and one miss rule is used.
- **Compile performance.** `process()` runs in the Rust core with a byte-budgeted LRU result cache, looked up before
  the safety scan; expensive passes are gated by their possible gain; new items of a request are compressed in
  parallel (at most 8 threads); reuse is scoped per conversation. Warm Compiler step: 1-6 ms on the planning machine.

### Known limitations
- **One team per install.** A shared or Docker install has roles but no per-team isolation yet: every signed-in
  user of a role sees the same runs. Namespaces arrive in the next release (C3 R1).
- **Moderation recall is a regression check, not coverage.** The positive corpus was written with the lexicon; a
  held-out set of paraphrases scores 0 of 8.
- **Attachments are observed, not compressed.** Their sizes are estimates and nothing is done to them; uploads over
  32 MiB are not hashed.
- **The proxy orchestrates in Python.** Rust makes each decision, but the order of steps lives in
  `interceptor.py`; the one Rust coordinator is planned (roadmap Stage 1).
- **Node and WASM expose the guard rules only**; no safety scan or redaction there.
- **OpenAI-style paths are forwarded, not compressed.**
- **Guard cost rules fail open by design** (`docs/guard-rules.md`); safety checks do not.
- **Experiments need stored content**, which is off by default.
- **Debug-build latency tests.** `cc-compiler`'s o0/o1 latency tests (100 ms) pass in release builds but not in
  debug builds.
