# Trust boundaries

Pilot readiness item 1's last gap: who can reach what, across the proxy, the dashboard, the database, the model
provider and the client. [security.md](security.md) documents each boundary's own threat model in depth (tokens,
tool filtering, budgets); this page is the map across all of them in one place, so a reviewer can trace one request
or one credential through the whole system without reading five sections to assemble the picture.

## The five components and what sits between them

```
        workspace token / API key          CC_UPSTREAM API key
Client ───────────────────────────► Proxy ───────────────────────────► Provider
                     (loopback by default;      (Anthropic/OpenAI; the operator's
                      CC_PROXY_HOST=0.0.0.0        own key, never the client's)
                      widens it, unauthenticated
                      unless a workspace token
                      is required)
                 │                      │
                 │ Postgres (CC_METRICS_DSN,        │ POST /api/push
                 │ app-level scoping, plus RLS      │ (push token in shared mode;
                 │ on 17 workspace-scoped tables     │ unauthenticated from a
                 │ — see below)                     │ loopback caller)
                 ▼                      ▼
                Database                    Dashboard ◄────── Browser / operator
                                             (loopback by default;        (signed session
                                             CC_DASHBOARD_HOST=0.0.0.0     cookie or bearer
                                             widens it, refuses to          token; CC_DASHBOARD_
                                             start with weak secrets)       ALLOWED_HOSTS)
```

The diagram is the proxy's world. An application that embeds the SDK is a sixth party that calls the provider itself with
its own key, with the control plane beside it, not in front of it: section 3d. Agent frameworks and the Claude Code CLI's
loopback relay sit inside that application: section 3e.

Every arrow below names its own file and the test that holds it to that behavior, the same convention
[security.md](security.md) uses.

## 1. Client → Proxy

- **Default bind**: loopback (`127.0.0.1`) only; `CC_PROXY_HOST` widens it, and the proxy logs a warning that it is
  now "reachable from the network (unauthenticated)" (`proxy/cc_proxy.py::_bind_address`).
- **Shared mode** (`CC_INSTALL_MODE=shared`, or any non-loopback bind): every request needs a workspace token
  (`ccwt_...`, in `x-api-key`, `Authorization: Bearer` or `X-CC-Token`); without one, the org's `unbound` policy
  decides (deny by default) — [security.md, "Workspaces and workspace tokens"](security.md#workspaces-and-workspace-tokens-shared-mode).
- **Local mode**: one implicit organization; no token required; this is the single-user default and is refused on a
  non-loopback bind (`_catalog.MODE_ENV`, `proxy/cc_proxy.py` around line 234).
- A workspace token's own shape is recognized and stripped from every header, scheme and case before the request is
  forwarded upstream — it is never sent to the provider (`proxy/cc_proxy.py`, "A workspace token's shape... never
  forwarded").
- What a bad, expired or under-scoped token gets back (refusal codes) is enumerated in
  [security.md](security.md#workspaces-and-workspace-tokens-shared-mode).

## 2. Proxy → Provider (Anthropic / OpenAI)

- `CC_UPSTREAM` names the provider (default `https://api.anthropic.com`); the proxy forwards the client's own
  request, transformed (compression, auto-cache, tool filtering, rule actions) but authenticated with the
  **operator's own upstream API key** — set once on the proxy's host, never read from or forwarded on behalf of
  the client's workspace token.
- Fail-open by design at nearly every pipeline stage (compression, guard, rule actions, auto-cache, content
  moderation): a broken stage logs an error step and forwards the request **unchanged** rather than blocking it
  (`proxy/cc_proxy.py`, repeated "forwarded unchanged" / "forwarded normally" comments). The one stage that is
  fail-closed on purpose is the tool gate (withheld tools are blocked, not passed through, if the gate itself
  errors — [security.md, "Tool filtering"](security.md#tool-filtering-shared-mode)).
- The provider only ever sees the compiled request; it is itself outside this system's trust boundary (an
  untrusted-but-necessary external party, same as any third-party API).
- On the OpenAI Responses API the provider also holds state the proxy never sees: server-held history
  (`previous_response_id`, `conversation`, stored prompts), the stored copy of each response (including text the reply
  guard withheld from the client) and the results of tools it runs itself. That state sits outside this boundary. A
  workspace can refuse it; see [responses-api.md](responses-api.md#what-context-compiler-cannot-see). Unlike the stages
  above, the Responses guard is fail-closed: a body or reply it cannot scan is refused (503), not forwarded.

## 3. Proxy → Database

- `CC_METRICS_DSN` (shared mode) or no database at all (local mode, nothing persists beyond the process).
- Scoping is mostly **application level**: every catalog/workspace/tool-access/budget query filters by workspace,
  namespace or catalog id in the query itself (`ws_decide`, `tools_visible_to`, the budget ledger reads). A bug in
  one of those filters is, for most tables, the whole boundary.
- **17 tables now carry a second, independent layer**: Postgres Row-Level Security (`rls.py`). This is additive and
  opt-in by session, not a default-on restriction: a session that never sets `app.workspace_ids` (every script,
  test, demo, the proxy's own batch writer, a local-mode install, an org-wide admin view) behaves exactly as
  before. Only the dashboard's own request-scoped connections set it, to the principal's actually-visible workspace
  ids (the same `catalog.workspaces()` call the application itself already trusts) — so a dashboard route that
  forgets its own WHERE clause now still shows nothing outside that scope, proven directly in
  [`test_rls_pg.py`](../python/tests/test_rls_pg.py) (a raw, unfiltered `SELECT` under a restricted session sees
  only its own workspace's rows, for every one of the 17 tables). Only SELECT is restricted; writes are untouched.
  Four scoping shapes, since the workspace link is carried four different ways (`rls.py`'s own docstring has the
  exact reasoning and the SQL):
  - **Direct** (`workspace_id` on the table itself): `cc_workspace_budgets`, `cc_budget_ledger`, `cc_budget_events`,
    `cc_guard_event_workspaces`, `cc_tool_access_decisions`, `cc_tool_access_minutes`, `cc_projects`.
  - **Run-joined** (`run_id`, via `cc_run_workspaces`): `cc_runs`, `cc_spans`, `cc_tool_decisions`,
    `cc_attachment_events`, `cc_run_projects`.
  - **Span-joined** (`span_id`, through `cc_spans.run_id`): `cc_telemetry`, `cc_annotations`, `cc_prompt_usage`.
  - **Project-joined** (`project_id`, through `cc_projects.workspace_id`): `cc_project_members`,
    `cc_project_bindings`.

  Left out on purpose, not by oversight: `cc_prompt_versions`/`cc_prompt_scores` are keyed by content hash, not by
  workspace (the same prompt text can legitimately be shared across workspaces — that's the point of the dedup);
  `cc_tool_policy`/`cc_cost_settings` are one row per organization, not per workspace; `cc_trace_steps` has no
  reliable run or span linkage to join on. These stay application-level only.
- **MCP gateway tables** (C3 R3): `cc_mcp_sessions` is a direct (`workspace_id`) table; `cc_mcp_servers` and
  `cc_mcp_snapshots` are org-scoped (a row shows only when its organization, through the server's asset, is a
  scoped workspace's). They are in addition to the 17 and are a backstop only: the Account routes that write them
  and the proxy's policy snapshot that reads them set no scope.
- **A2A gateway tables** (C3 R4): `cc_a2a_tasks`, `cc_a2a_contexts`, `cc_a2a_tickets` and `cc_a2a_push_configs` are
  direct (`workspace_id`) tables; `cc_a2a_agents` (through its `agent` asset) and `cc_a2a_cards` (through its agent) are
  org-scoped. Like the MCP gateway tables they are a backstop only: the proxy and the Account routes set no scope.
- **Gateway tables** (C3 R3 gateways): `cc_gateway_workspace_keys` is a direct (`workspace_id`) table; `cc_gateways` (its own
  `org_id`) and `cc_gateway_keys`, `cc_request_gateways`, `cc_gateway_costs` and `cc_gateway_reconciliations` (through
  `gateway_id`) are org-scoped. Like the MCP gateway tables they are a backstop only: the Account routes, the proxy and the
  reconciliation job set no scope.
- **Compile checkpoint tables** (C3 R3 cache recovery): `cc_checkpoint_conversations`, `cc_checkpoint_pins` and
  `cc_checkpoint_seen` hold keyed digests, levels and ids only (no content), in the proxy's own database. They carry
  `workspace_id` and are deleted with the workspace, but have **no RLS policy yet** (isolation part 2); the proxy
  writes and reads them with no workspace scope set. See [cache-recovery.md](cache-recovery.md).
- **Data-plane state stays in the customer's environment.** The checkpoint is compile state of the data plane
  (programme v3 D30): it is written to the proxy's own database (shared mode) or its own directory (local mode),
  never through a control-plane API and never sent to the dashboard or to telemetry (`/__cc_status.checkpoint` shows
  counts and codes only). A hosted control plane never sees it.
- What is and is not written to the database at all — by table — is the per-table [data-map.md](data-map.md); what
  is stored and its on/off switch is [security.md, "What is stored"](security.md#what-is-stored).

## 3b. Client → Proxy → remote MCP server (shared mode)

- The gateway route `/mcp/<workspace>/<server>` takes the same AQ tokens as LLM calls and then forwards, as the proxy's
  own request, to the **remote MCP server** a gateway row names. That server is a new untrusted party: it never sees
  the AQ token or any caller header (only the server's credential, held as a reference), its tool definitions are
  hashed and approved before they are shown, and its requests to the client are dropped. Only `https` endpoints on
  public addresses are accepted (loopback only with `CC_MCP_ALLOW_LOOPBACK_HTTP=1`; internal-network servers are
  unsupported, refused at registration and at connect), and redirects are never followed.
- Files and tests: `python/context_compiler/mcp_gateway.py`, `mcp_store.py`, `mcp_gateway_api.py`, `proxy/cc_proxy.py`
  (`_mcp`), `crates/cc-catalog/src/mcp_gate.rs`; `test_mcp_gateway.py`, `test_proxy_mcp_gateway.py`,
  `test_mcp_gateway_api_pg.py`, `test_mcp_store_pg.py`, `test_c3_demos.py`. Behaviour and limits:
  [mcp-gateway.md](mcp-gateway.md), [security.md](security.md#mcp-gateway-shared-mode).

## 3c. Client → Proxy → LiteLLM / Portkey, and LiteLLM / Portkey → Proxy (shared mode)

- **Outbound** (the proxy's upstream is a registered gateway): the gateway is a new third party to AQ's credentials. It
  never sees a AQ token, any `X-CC-*` header (except the signed relay hop marker, only to a gateway that is also registered
  inbound) or AQ's provider keys; a gateway address with no outbound profile is refused (`503 gateway_not_configured`), never
  sent AQ's provider keys. In `managed` mode the gateway key is the organization's, a reference to a secret, and a request no
  AQ token identified is refused (`gateway_identity_required`); the client does not see the key's spend or limits.
- **Inbound** (the gateway calls the proxy): the gateway is an *authenticated but not trusted* caller. Its `gateway_key` is a
  service principal's token (1 to 90 days, 2 live at most), optionally pinned to source networks on the socket address. Who
  the person is comes from their own AQ token (`user_token`), from an HMAC assertion only the gateway's hook can sign
  (`asserted`, LiteLLM only), or from nobody (`gateway_only`). A bare user header is never trusted, every ambiguity is
  refused, and access is the intersection of person and gateway. An assertion's replay window is 60 s with a nonce
  single-use per replica (no cross-replica store); the relay hop marker is single-use per replica.
- **The gateways' logs** are pulled by the dashboard process (not the proxy), over `https` to an address that passes the same
  checks as the MCP gateway's (host suffix allow-list, every resolved address re-checked, no redirect), with a credential
  held as a reference. Only an allow-list of fields is kept; the gateway's prompts and responses are dropped in Rust. The
  report-only job changes no budget and no decision.
- One trust domain per install: the Account routes are install-wide (any org admin sees every organization's gateways).
- Files and tests: `python/context_compiler/gateway_store.py`, `gateway_upstream.py`, `gateway_inbound.py`,
  `gateway_reconcile.py`, `gateway_api.py`, `gateway_core.py`, `integrations/litellm_gateway.py`, `proxy/cc_proxy.py`,
  `crates/cc-identity/src/gateway.rs`, `crates/cc-rules/src/reconcile.rs`, `crates/cc-telemetry/src/decision.rs`;
  `test_gateway_corpus.py`, `test_proxy_gateway_outbound.py`, `test_proxy_gateway_inbound.py`,
  `test_gateway_reconcile_pg.py`, `test_gateway_api_pg.py`, `test_gateway_store_pg.py`, `test_litellm_gateway_hook.py`,
  `test_c3_demos.py`. Behaviour and limits: [gateways.md](gateways.md),
  [security.md](security.md#gateways-portkey-and-litellm-shared-mode).

## 3d. Application (embedded SDK) → control plane (shared mode)

- **A new kind of component, with the provider key on its side.** In every boundary above the provider key belongs to
  the operator and sits on the proxy's host. An application that embeds the SDK **holds its own provider key and calls
  the provider itself**: the decisions run in its process, the control plane does not sit on the call path. It is
  therefore inside the trust boundary **of its own principal only**. It can bypass or patch the SDK, change its local
  verdicts, under-report its usage and drop its telemetry; it cannot see another principal's or workspace's policy,
  act as another principal, write into another workspace, raise or unblock a budget or keep a revoked token working
  beyond about 15 seconds while the control plane is reachable (at most the bundle lifetime while it is not). **For
  enforcement against the application's owner, use the proxy and give the application no provider key.** The org admin
  opts a workspace in (`proxy_only` is the default, per workspace).
- **Application → control plane** (`GET /api/runtime/{keys,policy,epoch}`, `POST /api/runtime/{lease,records}`, HTTPS only,
  redirects never followed, bounded timeouts): authenticated with the application's AQ token by the proxy's own
  resolver (the permission class `runtime`; no dashboard session reaches these routes). A person's token is presented
  again for `acting_as`. The workspace is the token's, never a header or query. What comes back is signed (Ed25519,
  `iss`, an audience equal to exactly the presented token ids, a monotonic expiry), holds only the principal's facts
  (tool names as workspace-salted digests, no other workspace's names, ids, rules or grants, no secrets) and is
  verified in Rust before use; signing keys are published at `/api/runtime/keys` and may be pinned
  (`agentqila login`). A bundle cached on disk (opt-in) is re-verified on every load.
- **Control plane ← application:** records are content-free and allow-listed on both ends, bound by the server to the
  credential that sent them (another workspace or principal is refused and counted; ids are namespaced by workspace), and
  priced by the server; budget leases are signed, host-bound and counted as spent while active. The application never
  receives another host's lease, a token, or a key other than the install's public ones.
- **What does not change:** the control plane is the only authority on identity, policy, spend and storage; token
  verification, the ledger, pricing and the audit log stay server-side. The provider remains an untrusted external party.
- Files and tests: `python/context_compiler/runtime_api.py`, `runtime_store.py`, `embedded.py`, `embedded_clients.py`,
  `embedded_control.py`, `sdk/nodejs/embedded.js`, `crates/cc-embed/src/{bundle,lease,runtime,ingest}.rs`,
  `crates/cc-identity/src/runtime_sign.rs`, `demo/c3/embedded_sdk.py`; `test_runtime_api_pg.py`, `test_runtime_store_pg.py`,
  `test_embedded_runtime.py`, `test_embedded_faults.py`, `test_embedded_clients.py`, `test_embedded_corpus.py`,
  `test_embedded_budget_pg.py`, `test_isolation_suite_embedded_pg.py`, `test_c3_demos.py`. Behaviour and limits:
  [embedded-sdk.md](embedded-sdk.md), [security.md](security.md#embedded-sdk-shared-mode).

## 3e. Agent → Proxy → remote A2A agent, and that agent → Proxy (shared mode)

- The gateway route `/a2a/<workspace>/<agent>` takes the same AQ credentials as LLM calls. It forwards, as the proxy's
  own request, to the **remote A2A agent** that a gateway row names. That agent is a new untrusted party:
  - it never sees a AQ token, a ticket or any caller header (only its own credential, held as a reference);
  - its card is hashed and approved before callers see it, and they see it republished with the gateway as the only
    interface;
  - its answers, stream chunks and push payloads are filtered (ids mapped, AQ metadata stripped, secret guard,
    moderation) before they reach the caller.

  Endpoints and push URLs follow the MCP gateway's address rules: `https`, public addresses re-checked at connect, no
  redirects. Push has no loopback exception.
- **The remote agent calling back** (its own LLM, MCP and A2A calls under a delegation ticket) is an *authenticated but
  not trusted* caller. The ticket counts only together with the agent principal's own credential (the ticket's
  audience). The chain is the ticket's, stored by AQ; a chain, header or metadata the agent sends is ignored and
  stripped. Every hop is decided again on the current snapshot when the auth epoch moves.
- **What crosses to the remote agent about people:** with `forward_identity: cc_jwt`, a signed assertion whose subject
  and actor ids are pairwise by default (keyed with `CC_A2A_PAIRWISE_KEY`), so no username leaves the install.
- One trust domain per install: the Account routes are install-wide.
- Files and tests: `python/context_compiler/a2a_gateway.py`, `a2a_store.py`, `a2a_push.py`, `a2a_gateway_api.py`,
  `a2a_core.py`, `identity.py` (`DelegationResolver`), `proxy/cc_proxy.py` (`_a2a`), `crates/cc-a2a`,
  `crates/cc-catalog/src/agent_gate.rs`, `crates/cc-identity/src/delegation.rs`; `test_a2a_gate_core.py`,
  `test_a2a_gateway.py`, `test_a2a_delegation.py`, `test_a2a_push.py`, `test_a2a_prober.py`, `test_a2a_store_pg.py`,
  `test_a2a_gateway_api_pg.py`, `test_proxy_a2a_gateway.py`. Behaviour and limits: [a2a-gateway.md](a2a-gateway.md),
  [security.md](security.md#a2a-gateway-shared-mode).

## 3f. Agent framework → embedded runtime → provider, and the Claude CLI → loopback relay (shared mode)

Framework middleware ([framework-middleware.md](framework-middleware.md)) adds no component to 3d: it places the
embedded runtime in a framework's own extension points. Two boundaries are new.

- **Framework ↔ runtime, inside the application's process.** There is no trust boundary here: the framework, the
  middleware and the runtime are the application's code. The middleware gives the runtime what it needs to decide (the
  model call's bytes through the governed client; a tool's name, never its input) and acts on the verdict by the
  framework's own mechanism (an error result, a cancelled tool, a thrown refusal). The application's owner can remove the
  middleware or call the provider directly; it is the same boundary as 3d, and **enforcement against the application's
  owner is the proxy's job**. What cannot be governed (the provider families the core has no family for, the OpenAI
  Responses API, what an allowed tool does, tool outputs until the next model call, handoff execution in the OpenAI
  Agents SDK, a tool's own LLM calls) is listed in the guide.
- **Claude Code CLI subprocess → loopback relay → provider.** The Claude Agent SDK runs the agent loop in a CLI
  subprocess that holds the application's provider key. Its model calls reach the provider only through a relay in the
  application's process: `127.0.0.1`, an ephemeral port, a 32-byte capability in the path, a `Host` check against DNS
  rebinding, two governed paths only, size and concurrency caps, and no redirects. The relay forwards through the same
  governed client as `rt.wrap`, with the CLI's own auth headers, and keeps no content. The CLI is an untrusted-ish child:
  it can be pointed around the relay by settings files or a key helper, which the process cannot prevent and detects
  after the turn by comparing governed and reported tokens; and its telemetry, OAuth and policy connections go straight
  to the vendor and are not model calls (the CLI is asked to skip them). Other local processes and web pages are
  stopped by the loopback bind, the capability and the Host check; a same-user process that can read the CLI's
  environment already holds the provider key. Threat model:
  [security.md](security.md#framework-middleware-and-the-loopback-relay).
- **What does not change:** the control plane remains the only authority on identity, policy, spend and storage; records
  are content-free and bound to the credential; a framework thread id is sent only as a keyed digest.
- Files and tests: `python/context_compiler/embedded_{frameworks,langchain,openai_agents,claude_agent,strands,relay}.py`,
  `sdk/nodejs/embedded-{frameworks,langchain,openai-agents,claude-agent,ai-sdk,relay}.js`,
  `crates/cc-embed/src/{runtime,ingest}.rs` (`tool_execute`, conversation digest, `TurnBook`); `test_fw_*.py`,
  `test_embedded_relay.py`, `test_fw_corpus.py`, `sdk/nodejs/test/frameworks/*.test.mjs`,
  `sdk/nodejs/test/embedded-relay.test.js`, `demo/c3/framework_middleware.py`.

## 4. Proxy → Dashboard

- One-way, best-effort: the proxy pushes live events to `POST /api/push` on `CC_DASHBOARD_URL` (default
  `127.0.0.1:8741`) so the dashboard's live feed and SSE clients update; nothing flows back from the dashboard to
  the proxy on this path.
- Auth on `/api/push`: a **push token** (`CC_DASHBOARD_PUSH_TOKEN`, role `pusher`, checked with a constant-time
  compare) in shared mode; a caller recognized as local (`security.is_local_request`) may push without a token —
  "nothing else is relaxed anywhere" (`dashboard/access.py` module docstring). If the proxy and dashboard are on
  different hosts, the push token is mandatory in practice (a non-loopback push has no local exemption).
- The push body is whatever the proxy's trace/telemetry layer builds — the same content rules as everywhere else
  (secrets redacted, content only if `CC_PROXY_STORE_CONTENT=1`); the dashboard does not re-validate it beyond
  shape, so a compromised proxy can feed the dashboard's live view anything, but cannot use this path to read or
  write the database (the push handler only broadcasts over SSE, `dashboard/server.py::push_event`).

## 5. Browser / operator → Dashboard

- **Default bind**: loopback; `CC_DASHBOARD_HOST` widens it. A shared-mode start refuses outright without
  `CC_SECRET_KEY`, `CC_ADMIN_PASSWORD` past the minimum length and off the built-in default-password list, and
  `CC_DASHBOARD_ALLOWED_HOSTS` set (`dashboard/security.py`: `InsecureStartup`, `MIN_SECRET_LEN`, `MIN_PASSWORD_LEN`,
  `DEFAULT_PASSWORDS`).
- **Deny by default, one permission per route**: every route declares exactly one of
  `public · read · content · write · delete · config · users · audit · restore · push · token`
  (`dashboard/access.py::ROUTE_PERMISSIONS`); an undeclared route is refused for everyone, admins included, and the
  same holds for WebSocket routes (closed 4401/4403, never handed to the app) —
  [`test_dashboard_access.py::test_every_route_declares_a_permission_and_no_entry_is_stale`](../python/tests/test_dashboard_access.py).
- **Credential precedence**: push token (role `pusher`) → dashboard API key (role `admin`) → a signed session
  token whose user still exists and is active, with the store's **current** role (never the token's own claimed
  role — a demoted or deleted user's old token stops working immediately, not at next reissue).
- **Transport for the token**: `Authorization: Bearer`, or — only for `GET /api/events` and the WebSocket routes,
  which cannot set headers — the HttpOnly session cookie set at sign-in, one cookie scoped per path so it is never
  sent anywhere else. Never accepted from a query string (would leak into logs and the `Referer` header).
- **Cross-site protection**: every WebSocket connection must carry an `Origin` equal to its own scheme, host and
  port — checked even on a loopback bind, so a malicious page open in the operator's own browser cannot open a
  WebSocket to `localhost:8741` on their behalf.
- `CC_DASHBOARD_ALLOWED_HOSTS` (comma list; `name` matches any port, `name:port` only that port) refuses a request
  whose `Host` header names a server this dashboard does not serve — DNS-rebinding and forwarded-host confusion
  both land here (`dashboard/access.py:568`).
- Decrypting a PII vault token (`restore` permission) is its own permission, separate from `content` — an operator
  who can read redacted content cannot necessarily unmask it.

## STRIDE by boundary

Pilot readiness item 1 was narrowed to "3 tables": the three groups of tables that Postgres Row-Level Security does not
cover. This section finishes the page with three tables. Table A takes the five boundaries above, Table B the
shared-mode extensions (3b to 3f), Table C the three table groups. Each cell names the mitigation and the test that holds
it, or says plainly that there is none. S = spoofing, T = tampering, R = repudiation, I = information disclosure,
D = denial of service, E = elevation of privilege. This is an internal analysis, not an independent penetration test
(ent-security-review report). Test paths are under `python/tests/`.

### Table A. The five boundaries

| Boundary | Threat | Mitigation | Test that covers it |
|---|---|---|---|
| 1. Client to proxy | S: a caller forges or replays a workspace token | Token shape checked, scoped, revocable; unbound policy denies by default in shared mode | [`test_proxy_workspace_tokens.py`](../python/tests/test_proxy_workspace_tokens.py) `test_each_outcome_row` |
| | T: a client changes headers so the provider key or another workspace's key is used | Token stripped, operator's provider key injected | `test_a_valid_token_is_stripped_and_the_provider_key_injected` (same file) |
| | R: a request cannot be tied to a workspace or run | Every token request is attributed; sub-agents follow the root | `test_every_token_request_is_attributed_and_subagents_follow_the_root` |
| | I: the token reaches the provider | Stripped from every header, scheme and case | `test_a_valid_token_is_stripped_and_the_provider_key_injected` |
| | D: token guessing or hammering | 21st failure from one address answers 429 with Retry-After | `test_the_21st_failure_from_one_address_is_429_with_retry_after` |
| | E: a token reaches tools or budget it was not granted | Tool gate fails closed; budget refusals belong to their run | [`test_tool_gate_core.py`](../python/tests/test_tool_gate_core.py) `test_the_wrapper_filters_and_withholds`; [`test_proxy_budgets.py`](../python/tests/test_proxy_budgets.py) `test_a_budget_refusal_belongs_to_its_run`. Open: the default local bind is unauthenticated by design (single user, loopback). |
| 2. Proxy to provider | S: the proxy talks to a look-alike upstream | `CC_UPSTREAM` is operator configuration, not request data; TLS verification is the HTTP client's default (rustls and webpki-roots bumped, review F-05) | No dedicated test. Recorded as operator control. |
| | T: a stage changes a request wrongly | Fail-open stages forward unchanged; the guard on the Responses API fails closed | [`test_proxy_guard.py`](../python/tests/test_proxy_guard.py) `test_guard_error_fails_open` |
| | R: what was sent upstream is unknown | Trace steps record the stage actions, content off by default | [`test_proxy_content_off_pg.py`](../python/tests/test_proxy_content_off_pg.py) `test_no_prompt_or_reply_text_in_any_table_when_content_storage_is_off` (needs Postgres) |
| | I: secrets or PII leave in the prompt | cc-safety secret and PII scan (xAI, Groq, Perplexity, Fireworks keys added in this review) | `detects_xai_groq_perplexity_fireworks_keys` in `crates/cc-safety/src/patterns.rs` |
| | D: provider outage or slow stream | Timeouts, budget refusals; no queue guarantee | Not claimed as covered |
| | E: none specific to this arrow | | |
| 3. Proxy to database | S: a connection as another role | Tenant role, startup refuses without it in shared mode | [`test_rls_inventory_pg.py`](../python/tests/test_rls_inventory_pg.py) `test_a_platform_table_under_the_role_is_permission_denied` |
| | T: rows written naming another workspace | Restrictive policy with a check on every tenant table | `test_every_tenant_table_has_a_restrictive_policy_for_all_commands_with_a_check`, `test_the_role_cannot_write_rows_naming_another_workspace` |
| | R: changes are not attributable | Audit log with actor | [`test_dashboard_audit_actor.py`](../python/tests/test_dashboard_audit_actor.py) |
| | I: cross-workspace reads | RLS on 17 tables, proven with a non-superuser role | [`test_rls_pg.py`](../python/tests/test_rls_pg.py) `test_every_direct_table_enforces_workspace_isolation` |
| | I: SQL injection | Review F-06: every dynamic SQL string is an allow-listed identifier or an internal literal; values are parameters | The scan is described in the report; no per-site test. |
| | D: a long query holds the pool | Statement timeouts on the sweepers and pulls | Not claimed as covered |
| | E: a session that never sets the tenant setting sees everything | By design for the platform role only | `test_a_session_that_never_sets_the_guc_sees_everything_unrestricted` documents it |
| 4. Proxy to dashboard (`/api/push`) | S: anyone posts events | Push token (constant-time compare); loopback exemption only for a local caller | [`test_dashboard_access.py`](../python/tests/test_dashboard_access.py) `test_unauthenticated_push_is_401_off_loopback` |
| | T: forged events change the live view | Accepted: the push path only broadcasts, it cannot write the database | `test_api_key_is_admin_and_push_token_only_pushes` |
| | R: pushes not attributed | Role `pusher` in the audit hook | Not separately tested |
| | I: the push token travels in clear over http | Warning logged once (`metrics/broadcast.py::_warn_if_token_in_clear`) | No test. Operator control: use https. |
| | D: push flood | Bounded queue at the sender; per-address rate limit at the dashboard | Rate limit exercised only indirectly |
| | E: a pusher reaches other routes | Push token holds only the `push` permission | `test_api_key_is_admin_and_push_token_only_pushes` |
| 5. Browser to dashboard | S: stolen or forged session | Signed tokens, store role wins, deleted or deactivated user rejected at once | `test_forged_expired_and_garbage_tokens_are_401`, `test_token_of_deleted_user_is_rejected`, `test_store_role_wins_over_token_claim` |
| | S: password guessing | scrypt N=2^17; failed sign-ins audited; per-address and per-account block after 10 a minute (review F-03) | `test_repeated_failed_sign_ins_are_refused_before_scrypt` in [`test_dashboard_security_headers.py`](../python/tests/test_dashboard_security_headers.py) |
| | T: cross-site request forgery | Bearer header for the API; the only cookie is SameSite=Strict, HttpOnly, path scoped, and counts only for the live stream; WebSocket needs a same Origin | `test_session_cookie_counts_only_for_the_live_stream`, `test_websocket_wrong_or_missing_origin_is_refused_even_signed_in_on_loopback` |
| | R: admin actions not recorded | Audit write on logins, refusals, resumes, restores | `test_websocket_resume_is_audited_with_the_actor_and_never_the_edited_text` |
| | I: framing, sniffing, referrer leak | CSP, X-Frame-Options, nosniff, Referrer-Policy; HSTS over https (review F-02) | `test_headers_present_without_hsts_over_http`, `test_hsts_only_over_https` |
| | I: error text leaks internals | Three raw driver messages replaced (review F-04). Others remain open (report). | Not tested per site |
| | D: request flood | Per-address limit, 5000 a minute | Not tested; the key is the peer address, so behind one reverse proxy all users share a bucket (report F-09) |
| | E: a role reaches a permission it lacks; DNS rebinding | One permission per route, deny by default; Host allow-list before authentication | `test_every_route_declares_a_permission_and_no_entry_is_stale`, `test_undeclared_route_is_refused_even_for_admin`, `test_host_refusal_comes_before_authentication` |

### Table B. Shared-mode extensions (3b to 3f)

| Boundary | Threat | Mitigation | Test that covers it |
|---|---|---|---|
| 3b. MCP gateway | S/T: a server changes tool descriptions after approval | Digest of the approved tools; a changed description quarantines | [`test_mcp_gateway.py`](../python/tests/test_mcp_gateway.py) `test_a_changed_description_quarantines_on_the_next_probe` |
| | I: upstream secret reaches the caller, or caller headers reach upstream | Secret injected at the gateway; session id never returned | `test_upstream_gets_the_secret_and_no_caller_header`, `test_the_upstream_session_id_never_reaches_the_client` |
| | E/SSRF: an administrator points a server at the metadata address or an internal host | Registration and connect-time address rules (`mcp_store.check_endpoint`, `address_allowed`) | [`test_mcp_store_pg.py`](../python/tests/test_mcp_store_pg.py) (needs Postgres) `test_endpoint_host_is_normalised_before_the_loopback_and_link_local_checks`; `test_outbound_url.py` covers the shared helper |
| | E: a call to a tool not granted | Refused call never reaches upstream | `test_refused_call_never_reaches_the_upstream` |
| 3c. LiteLLM / Portkey gateway | S: a gateway key used from the wrong place | Per-gateway keys, revocation, reconciliation | [`test_gateway_core.py`](../python/tests/test_gateway_core.py), `test_gateway_store_pg.py` (needs Postgres) |
| | T/R: usage reported by the gateway is wrong | Reconciliation records the difference | `test_gateway_reconcile_pg.py` (needs Postgres) |
| 3d. Embedded SDK to control plane | S: an application claims another workspace | Control-plane token per workspace, loopback-only unless configured | [`test_embedded_budget_pg.py`](../python/tests/test_embedded_budget_pg.py) (needs Postgres) |
| | D: control plane down | Embedded runtime keeps working with last known state; stated in section 3d | Not claimed as covered |
| 3e. A2A gateway | S: a rogue agent card | Card digest observed; changes quarantine | [`test_a2a_gateway.py`](../python/tests/test_a2a_gateway.py) |
| | E/SSRF: push-notification URLs aimed at internal hosts | Allow-list, public-address rule, re-check on every delivery attempt | [`test_a2a_push.py`](../python/tests/test_a2a_push.py) `test_every_delivery_attempt_is_rechecked_and_a_lost_grant_drops_the_queued_job`; the Rust rule in `crates/cc-a2a/src/push.rs` |
| | I: a secret in a webhook body | Redacted or dropped | `test_a_secret_in_a_webhook_is_redacted_with_redact_and_dropped_with_block` |
| 3f. Agent frameworks and the CLI relay | S: another local process uses the relay | Loopback only; per-session token | [`test_embedded_relay.py`](../python/tests/test_embedded_relay.py) `test_a_project_header_from_the_client_is_ignored`, `test_a_refused_call_reaches_the_upstream_zero_times`. No test of a second local process using the relay: recorded as a gap. |
| Administrator-configured outbound URLs (alerts, rule webhooks, breakpoint alerts, connectors, SSO issuers) | E/SSRF: an administrator targets 169.254.169.254, localhost or a private host | Review F-01: `outbound_url.py` refuses non-http(s), link-local, unspecified, multicast and metadata names in every mode, and loopback or private targets in shared mode | [`test_outbound_url.py`](../python/tests/test_outbound_url.py) |

### Table C. The three table groups outside Row-Level Security

These stay application-level by design ([security.md](security.md), pilot readiness item 1). The question for each is
what a reader with only the tenant role, or a bug in an application filter, could do.

| Tables | Why not RLS | STRIDE entry | Mitigation | Test or evidence |
|---|---|---|---|---|
| `cc_prompt_versions`, `cc_prompt_scores` | Rows are keyed by content hash and shared across workspaces on purpose | I: a workspace learns that another workspace used the same prompt text (hash presence); T: another workspace's score changes a shared row | Only hashes and scores are stored, no prompt text outside the content tables; content tables are RLS covered and off by default | `test_rls_inventory_pg.py::test_every_cc_table_is_classified_and_every_classified_table_exists` (the classification is deliberate and checked). Residual: hash presence is observable. |
| `cc_tool_policy`, `cc_cost_settings` | One row per organisation, not per workspace | T/E: a workspace administrator edits the organisation row; I: a workspace reads org-wide settings | Writes need the `config` permission at the dashboard; local mode has one organisation; multi-organisation exists only in shared mode | `test_dashboard_access.py::test_operator_cannot_change_settings_rules_users_or_purge`. Residual: no database-level stop; an application bug in the filter is not caught by Postgres. |
| `cc_trace_steps` | No reliable run or span link to scope by | I: trace steps of another workspace readable through an application filter bug; steps hold stage names and counts, not text | Content is not stored here; queries are scoped by run set; content off by default | `test_proxy_content_off_pg.py::test_no_prompt_or_reply_text_in_any_table_when_content_storage_is_off` (needs Postgres). Residual: stage metadata and counts. Closes with R3 isolation part 2. |

## What is explicitly out of scope here (and where it is covered)

- **The provider's own trust boundary** (what Anthropic/OpenAI do with a forwarded request) — not this system's to
  document; out of scope by design.
- **The operating system / container boundary** (who can read the proxy's or dashboard's process memory, the
  `~/.context-compiler` key files on disk, or the Postgres data directory) — covered by the deployment, not by this
  application; [security.md, "A shared install"](security.md#a-shared-install-a-team-server) lists the key files
  and their permissions, but filesystem and container isolation are the operator's responsibility.
- **Database-level isolation beyond the 17 RLS-covered tables** — section 3 above lists them and names the three
  (hash-keyed, org-wide, or unreliably-linked) tables intentionally left application-level only. Tracked in
  pilot-readiness.md item 1, closing fully in R3.

## Local investigation artifacts (2026-11-10)

`context_compiler.workbench` is an explicitly invoked local operator tool, not a shared-service authorization endpoint. It accepts operator-supplied authorized test material; it cannot authenticate reviewer identity, verify source request ownership or infer client consent. It refuses shared mode and local-process privacy modes other than standard. A standalone process uses the configured environment privacy floor and does not query production database settings; this does not authorize promotion from protected production storage. Both artifact IO and model calls need separate opt-ins. Only a pinned Chat Completions endpoint is contacted, through `eval_net` (checked/pinned DNS, no redirects, bounded response and timeout); tool proposals can only consume exact sequential fixtures. HTTPS is required when sending an API key. Private/local model servers are supported in local mode; no live tool transport or arbitrary target code is available.

Case files contain pattern-redacted text, tool definitions and fixture data, with a private workspace-bound keyed digest. No original content is saved. Reviewer attestations and reports contain fixed labels, identifiers and measured numbers, with no prompt/tool/model-output copy. They are local attestations, not authenticated approval or signed provenance. CLI IO errors print fixed reason codes. New output sinks are leakage classes `workbench_artifacts` and `workbench_evidence`; `test_workbench.py` drives them with canaries. These local opt-in test artifacts are separate from production client content-storage settings: no existing trace content is read or automatically promoted. The sandbox does not invoke the CLI and records these cells as unverified with an explicit reason, not a claimed end-to-end proof. Suffix classification uses `.workbench-case.json`, `.workbench-review.json` and `.workbench-report.json`; unclassified files retain the stricter `temp_files` fallback.

The validated model endpoint is routing configuration and retains a usable IP literal. It is not treated as captured context; credentials, query strings, fragments, control characters and redactable URL material outside an IP literal are refused before the case is saved. It is pinned by review and is not copied to the score-only report.

Files are exclusive-created with POSIX mode 0600; Windows directory ACLs are operator-controlled. There is no automatic retention, encryption-at-rest implementation or export of the key. Review edits invalidate the digest, but a local operator possessing the key can create a new attestation; it is not a security boundary against the host owner. See [workbench.md](workbench.md) for limits and handover for the remaining shared-service prerequisites.

## Encrypted workflow revisions (2026-11-11)

`workflow_store.py` accepts explicitly supplied workflow snapshots. Captured prompts, responses, configuration, context and tool events are secret-cleaned and envelope-encrypted before SQL, including in Standard mode; metadata-only capture is the default and Sealed refuses disclosure/capture. Encryption uses the native AES-GCM envelope engine with the existing per-org key provider (or a server-only local wrapping key). AAD binds org/workspace/revision context. There is no DB-side decryption or key column. Stable workspace-keyed digests and opaque authenticated actor references use a separate server-only version key. Snapshot integrity and envelope context are verified on reads. Missing, unavailable or disabled keys never produce plaintext fallback writes.

All five `cc_workflow*` tables have tenant RLS and explicit query predicates. Immutable version/review metadata grants only read/append; tenant ciphertext rows allow deletion but not mutation; owner rotation may replace envelope headers only, preserving payload bytes and all revision metadata. `workflow_api.py` uses existing read/write/content/config permissions, a concrete workspace, and strict audit before disclosure/mutation. The UI reveals content only on explicit authorized requests, clears it on auth changes, disables browser autocomplete and never saves it in web storage. `run-version` uses decrypted data only in memory and stores request/response/fixture transcripts back as encrypted, revision-pinned reports; credentials are excluded. Imported observations remain operator supplied, and promotion remains denied.

Leakage classes `workflow_ciphertext` and `workflow_metadata` cover raw database cells; actual PostgreSQL canary and tenant-role tests drive this separate ingestion path. It does not automatically capture production clients or bypass their storage permissions. Expiry denies content immediately. A dashboard startup worker also purges expired ciphertext in bounded transactions (at most 1,000 rows per table), using SKIP LOCKED so replicas cooperate. It starts in an empty context and refuses authenticated request scope before acquiring the owner pool. It never decrypts data or deletes version/review metadata. Read-only dashboard instances skip maintenance. Existing stores and backups are not retroactively migrated. Host compromise and authorized plaintext processing are outside at-rest confidentiality. The bounded rotation job now includes retained workflow snapshots, experiment reports and install-global rule history; old wrapping keys must remain enabled until a complete scan has no failures. See [encrypted-workflows.md](encrypted-workflows.md) and the integration handover.

## Automatic workflow capture from the proxy (2026-11-11)

Plan: `docs/superpowers/plans/2026-11-11-auto-workflow-capture.md`. The proxy can record each proxied run's agent definition (system prompt, tool set, model, settings) as a workflow version. It is a per-client-profile switch, `protection.workflow_capture`, decided in Rust (`cc_safety::privacy::workflow_capture_effective`, `cc_manifest::workflow::capture`). The request thread only keeps a reference to the request bytes and adds response byte counts (integer additions). Parsing, fingerprinting, encryption and SQL run on the trace writer thread, which reads the matched profile's privacy floor from the trace (P12).

What is stored, per mode:

| Mode | Stored | Not stored |
|---|---|---|
| `off` (default; built-in profiles and the safe default never capture) | Nothing: no workflow, version, run link or notice row. | Everything. |
| `metadata` | A workflow id (uuid5 of workspace and agent; the agent name is not stored). A version row only when the definition fingerprint changes: ids, ordinal, `origin='captured'`, `run_id`, `definition_fingerprint` (keyed BLAKE3), `definition_record` (part digests, tool count, per-tool digests keyed by a keyed digest of the tool name, MCP server digests), digest = fingerprint, counts 0. A run link per request (`cc_workflow_run_links`) with content-free `counts`: message count by a fixed role set, turns, decoded request and response bytes, and `complete`. Capture notices (fixed codes and times). Approvals (actor ref or rule id, digest), promotions (target, digest, actor ref), the approval policy, and audit rows with ids, digests and fixed codes. | System prompt, tool names, tool descriptions and schemas, model name, settings values, message turns, responses. |
| `content` | Everything in `metadata`, plus for a new version the definition snapshot (system prompt, model, settings, tools) as secret-redacted envelope ciphertext in `cc_workflow_artifacts`. | Message turns (user, assistant, tool) and responses, in any mode. No plaintext content column. |

Tool names are stored only as keyed digests (`derive_key("cc-workflow-tool-name-v1", secret || workspace)`); MCP server names likewise, with an `mcp-server` prefix in the hashed input. The dashboard shows part names and counts, never names.

Refusals and limits:

- **Sealed.** `content` is refused when the effective privacy mode is Sealed (the workspace mode combined with the profile's floor) and lowered to `metadata`, with the notice `capture_content_sealed`. A profile that sets both `privacy_mode: sealed` and `workflow_capture: content` is refused at load. Content storage off on the profile also lowers content to metadata (`capture_content_storage_off`).
- **Size cap.** Live captured ciphertext is capped per workspace (`CC_WORKFLOW_CAPTURE_CONTENT_CAP_BYTES`, default 64 MiB). At the cap content capture stops, metadata continues, and the notice `content_cap_reached` shows in the workflow history panel.
- **Retention.** Content 30 days (`CC_WORKFLOW_CAPTURE_CONTENT_DAYS`). Metadata 180 days (`CC_WORKFLOW_CAPTURE_METADATA_DAYS`) for run links and notices. Version rows are immutable (existing trigger) and are not deleted by retention. Read access to content stops at expiry.
- **Approval.** Capture never waits for a person. Promotion (regression case, baseline, release gate) needs an approval bound to the version digest, by a person other than the author or by the workspace rule.

Leakage: every new column and table is in the `workflow_metadata` cell (ids only in every profile). `test_leakage_harness.py::test_auto_workflow_capture_columns_are_ids_only` checks the classification. `test_workflow_capture_pg.py::test_leakage_cell_new_columns_hold_no_planted_canaries_with_capture_off_or_metadata` plants canaries in the system prompt, tool names and schemas and the turns, then scans every `cc_workflow*` row and the related audit rows with capture off and metadata (needs `CC_TEST_POSTGRES_DSN`).

## Unknown Responses item types (2026-11-12, decision W20)

On boundary 1 and 2 the proxy normally refuses a Responses item it cannot read. The `codex` profile instead uses
`unknown_items: scan_and_forward`: an unknown item crosses to the provider (or back to Codex) after every string in it
went through the safety scan, but no rule interprets it. Items shaped like tool calls or results, deeply nested or
oversized items are still refused, so the tool gate cannot be bypassed this way. `CC_UNKNOWN_ITEMS=refuse` restores the
strict rule install-wide. Only type tokens, client ids, versions and counts are recorded (`/__cc_status.unknown_items`).

## How to re-check this page

Every boundary above names the file and (where one exists) the test that holds it to this behavior. Re-reading
this page after a change means re-reading those files, the same way the rest of this programme's documentation is
kept honest — not re-deriving the trust model from scratch.


Workbench M2a compiler receipts extend the existing `cc_context_manifest.units` metadata sink and its `context_units` leakage class. Only fixed compiler pass names, bounded token/node counts, cache origin and candidate reversion survive native validation. They contain no labels, paths, arguments or content. Old rows remain unknown. The predecessor read is explicitly workspace-, agent- and conversation-scoped; ambiguous equal timestamps return no data. It infers temporal adjacency only, never causal tool linkage.


M2b prerequisite: `cc_rule_versions` stores exact rule configuration only as ccenc2 ciphertext with AAD `rule_revision/<keyed digest>` in the install-global `ws_default` configuration domain. It follows `cc_rules` global-configuration ownership (tenant role SELECT only), not a claim of per-workspace rules. The native engine stamps the revision of the rule under its snapshot lock. The stable `CC_WORKFLOW_VERSION_KEY` creates the reference; the encryption provider protects the body. Missing keys produce unavailable provenance, never an unkeyed fallback. Sealed mode skips historical configuration content and reports sealed provenance; policy edits remain possible. Other configuration writes with history enabled must preserve old/new revisions transactionally; the loader records only currently observed effective rules, never fabricated past versions. Existing current `cc_rules` storage is not retroactively encrypted by this change. Historical ciphertext remains immutable; rotation/erasure lifecycle for this new configuration store remains a review dependency. Leakage classes: `rule_history_ciphertext`, `rule_history_metadata`.

Correlation contract: trace and usage request UUIDs are the shared namespace. `cc_rule_firings.correlation_id` stores a native-validated canonical UUID for new events; old opaque `request_id` values remain untouched and uncorrelated. Optional tool-call references are keyed and workspace/run-separated, absent without a key, workspace, valid run UUID or sufficiently long ID. An identity helper alone does not establish that every producer propagates a tool-call link; the M2b timeline must keep missing links explicit.


## Flight recorder and diagnostic evidence (2026-11-11)

`cc_flight_events` is a metadata-only sink: native projection keeps bounded static message roles/counts, server UUIDs, keyed workspace/run tool references and fixed evidence/outcome codes. It excludes prompt text, tool names, arguments, results and raw call IDs in every privacy profile. Tenant RLS permits scoped read/append; owner retention and workspace erasure delete metadata. Leakage class `flight_metadata` and `test_flight_store_pg.py` cover canaries. The run flight-recorder endpoint uses the existing scoped run-family lookup; the UI clears obsolete state on workspace/run changes and distinguishes proxy-observed proposals from client/provider-reported results. Exact IDs join records; timestamps only order presentation. Legacy missing policy revisions remain unavailable.

Replay and release-evidence POST routes require read/write/content permission, workspace scope, an audit attempt and an approved immutable revision. Replay verifies reconstructed requests and exact ordered fixtures in native code and makes no network or tool calls. Derived reports and signed receipts use the existing encrypted experiment sink, with expiry pinned to the source revision. Release assessment rejects duplicate inputs, incompatible configurations, missing measurements and tampered receipts. Prices, latency and recorded execution remain operator supplied. Diagnostic gates never authorize production promotion; production execution and rollout evidence are outside this assessment.

Envelope rotation opens wrapping headers only. The org-admin endpoint requires a successful audit attempt before its inventoried owner-role checkout; all content/artifact/report queries filter the explicit organization before scanning or returning cursors. Tenant UPDATE privileges remain unchanged. Owner updates condition on the previous ciphertext; SQL triggers prohibit revision-metadata or encrypted-payload changes. Resume cursors pin the current key version, batches are bounded, and competing row locks refuse a batch. Failed rows remain under their old key; retry a complete scan after repair and retain all old keys until every batch succeeds. Cross-provider-family changes remain refused while retained envelopes exist. No key material enters SQL or browser state.

Client MCP/agent restrictions are additional to catalog grants, verified identity and delegation checks. They refuse before probes/forwarding and cannot grant catalog access. User-agent profile matching is routing configuration, not authentication. Host-owned `CC_AGENT_CLIENT_PROFILES` binds catalog asset IDs to target profiles; inbound checks use the last verified identity-chain principal, never caller claims in metadata. Applied inline MCP profiles require an exact configured gateway URL/workspace/server, so an allowed label cannot redirect execution. Peer transport remains unavailable and refused by the existing agent transport boundary; profile allow-lists do not enable a peer transport.
