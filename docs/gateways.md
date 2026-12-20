# Portkey and LiteLLM gateways (shared mode)

AgentQila (AQ) works with a [LiteLLM](https://docs.litellm.ai) proxy or a [Portkey](https://portkey.ai)
gateway in **both directions**. It does not replace the gateway: the gateway keeps its routing, retries, fallbacks, keys
and spend; AQ keeps who may do what, and checks that its cost agrees with the gateway's.

- **Outbound: AQ in front of the gateway.** The client talks to AQ; AQ identifies the caller, applies the usual
  decisions (tool filter, budget, guard, moderation) and forwards the request to the gateway instead of to the
  provider (`CC_UPSTREAM` is the gateway).
- **Inbound: AQ behind the gateway.** Clients talk to the gateway; the gateway calls AQ as if AQ were its provider, with
  a AQ `gateway_key`. AQ identifies the gateway and, safely, the person behind it, applies the same decisions and
  forwards to the real provider.

It runs in **shared mode only**. In local mode nothing is built: no profile, no inbound path, no job, and `CC_UPSTREAM`
pointing at a gateway stays the plain pass-through it always was (client headers forwarded as before). Every decision
about headers, identity and cost is made in Rust (`cc-identity` contract 3, `cc-rules` reconcile, `cc-telemetry`
decision summary); Python carries the HTTP, the database and the records.

Contents: [What it answers](#what-it-answers) · [Register a gateway](#register-a-gateway-org-admin) ·
[Outbound](#outbound-cc-in-front-of-the-gateway) · [Inbound](#inbound-cc-behind-the-gateway) ·
[Relays](#relays-cc--gateway--cc) · [Budgets](#cc-budgets-and-gateway-budgets) · [Reconciliation](#cost-reconciliation) ·
[Settings](#settings) · [Records](#records) · [Limits](#limits) · [Checks](#checks)

## What it answers

| Question | Answer |
|---|---|
| Can AQ sit in front of our gateway without breaking what the gateway does? | Yes. Allow-listed gateway headers (below), virtual keys and body fields AQ does not govern (`metadata`, `user`, `tags`) reach the gateway unchanged. AQ adds only its opaque request id to the gateway's metadata header. |
| Does anything of AQ's leak to the gateway? | No. AQ tokens, scope headers, the hop key and AQ's own provider keys (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`) are never sent to a gateway; `X-CC-*` headers are stripped. In `managed` mode the gateway key comes from a secret reference. |
| Can the gateway route to AQ and still attribute each call to a person? | Yes: through the person's own AQ token (`user_token`) or an HMAC assertion signed by AQ's LiteLLM hook (`asserted`). Access is the intersection of the person and the gateway (chain `[person, gateway]`). |
| Can a client forge a person through a gateway? | No. There is no unsigned user header; an assertion needs a secret only the gateway's hook holds. Every ambiguity is a refusal. |
| Does AQ's cost agree with the gateway's? | The reconciliation job compares AQ's usage with each gateway's own log, per gateway and direction, and gives the verdict `ok` within 1% of the gateway's total, else `drift`, with a class for every discrepant request. |
| Is any spend counted twice? | No. One charge per request, by the AQ replica that identified it. The gateway's figure is stored only for reconciliation, never in a budget, the ledger or a page total. |
| Do the gateway's logs bring prompts into AQ? | No. Only ids, model, token counts, cost, currency, cache flag and timestamps are kept (below). |

## Register a gateway (org admin)

Account › Gateways (or `GET/POST /api/account/gateways`, `PATCH/DELETE …/{gateway_id}`; org admins only). One row per
real gateway:

| Field | Meaning |
|---|---|
| `kind` | `litellm` or `portkey`. |
| `base_url` | The gateway's address (`https://`; plain `http://` on loopback only with `CC_GATEWAY_ALLOW_LOOPBACK_HTTP=1`, tests and demos). |
| `admin_url` | Where AQ pulls logs (Portkey default `https://api.portkey.ai/v1`; LiteLLM: its base URL). |
| `log_credential_ref` | A reference to the credential for the log pull (below). |
| `outbound`, `outbound_credentials` | AQ in front of this gateway; `managed` (default) or `client` ([below](#outbound-cc-in-front-of-the-gateway)). |
| `default_key_ref`, `default_virtual_key_ref`, `portkey_config_id`, `litellm_key_header_name` | The managed credentials; the last two are Portkey-only and LiteLLM-only. |
| `inbound`, `inbound_identity`, `principal_id`, `assertion_secret_ref`, `source_cidrs` | AQ behind this gateway; the identity mode; the gateway's service principal; the assertion secret (LiteLLM, `asserted`); optional source networks (at most 32). |

**Credentials are references, never values.** A reference is `env:CC_GW_SECRET_<NAME>` or `file:<path inside
CC_GATEWAY_SECRETS_DIR>`; the fixed prefix means a reference can never name another setting. Anything else, a pasted
secret included, is refused (400) with a fixed message that does not echo it. The value is read when used and is never
stored, returned, logged or put in a record. `CC_GATEWAY_ALLOWED_HOSTS` (comma-separated host suffixes, each starting
with a dot) pins which hosts a gateway URL may use.

**Where it connects.** `https://` only, redirects are never followed, and every resolved address is checked again at
connect (the MCP gateway's rule), which connects to the checked address. Writes that take something away (a mode or URL
change, a replaced or removed key, a revoked gateway key, inbound or outbound switched off, CIDR narrowing, a delete)
withdraw on every replica at once and wait for the replicas' acknowledgement (`replicas: {acked, pending}`). Switching
a direction **on** or widening the CIDRs applies within 30 s (the replicas' cache).

**One trust domain per install.** The Account console is install-wide today, like the MCP gateway's: an org admin sees
and edits every organization's gateways, their keys and reconciliation runs. The rows stay organization-scoped (a
gateway is created in `org_id`, default `org_default`; a key names a workspace of the gateway's own organization), and
the outbound gateway must be `org_default`'s. A multi-organization install is not supported for gateways yet.

`GET …/{gateway_id}/config-snippet` gives the lines to put in the gateway and in AQ. A snippet never holds a key or the
contents of a reference; it uses **placeholders** you replace, listed with each snippet: `os.environ/CC_GATEWAY_KEY`
(LiteLLM reads the key from its own environment: set `CC_GATEWAY_KEY` there to the gateway key), `REPLACE-WITH-CC-GATEWAY-KEY`
(Portkey configs have no environment idiom) and `https://REPLACE-WITH-CC-PROXY-HOST` (AQ does not know the address at which the
gateway reaches the proxy). The model names in the snippets are examples.

## Outbound: AQ in front of the gateway

Point the proxy at the gateway (`CC_UPSTREAM=<base_url>`) and register the same address with `outbound` on. The profile
applies when the scheme, host and port of `CC_UPSTREAM` equal an outbound row's (the path is ignored). At most one
outbound gateway exists per install. Nothing else changes for the client: it still sends its AQ token.

If `CC_UPSTREAM` equals **any** registered gateway's address (any organization, any direction) and no outbound profile
applies (outbound switched off, for instance), requests are refused `503 gateway_not_configured`: AQ's provider keys are
never sent to a gateway host.

### Two credential modes

| | `managed` (default) | `client` |
|---|---|---|
| Whose gateway key | The organization's: from `default_key_ref`, or the workspace's own `key_ref` (a virtual key per workspace, `PUT …/workspace-keys/{workspace_id}`; Portkey also a `virtual_key_ref`). Teams never hold it. | The client's own. |
| Client credential headers | **Removed**, then AQ injects the key: LiteLLM `Authorization: Bearer <key>`; Portkey `x-portkey-api-key` (plus `x-portkey-virtual-key` and `x-portkey-config` when configured). | **Pass.** The AQ token must travel in `X-CC-Token`. |
| Reply headers | Only the gateway's id and cache headers reach the client ([below](#what-the-client-gets-back)). | All pass. |
| A request with no AQ token | **Refused** `401 gateway_identity_required` (also with `unattributed_requests = flag`): the organization's key is never spent on a request nobody identified. | Passes under the client's own key. |
| Key cannot be used | A reference that is set but cannot be read: `503 gateway_key_unavailable`. No key at all: `503 gateway_key_missing`. | n/a |

The credential headers are, for **LiteLLM**, every header it authenticates from: `Authorization`, `x-api-key` (the
Anthropic-family `/v1/messages` route), `x-litellm-api-key`, `api-key`, `x-goog-api-key` and
`Ocp-Apim-Subscription-Key`, plus the deployment's configured key header (`litellm_key_header_name`, which the proxy
strips in every spelling). For **Portkey**: `x-portkey-api-key` and `x-portkey-virtual-key`; in client mode
`Authorization` and `x-api-key` also pass (they carry the provider key in provider-slug mode). In `managed` mode both
kinds' headers are removed from either gateway's requests. A `ccwt_` value in any of them is refused `401
invalid_credential` (a AQ token travels only in `X-CC-Token` in client mode); a AQ token percent-, base64- or
JSON-escaped is not detected, which only its holder can do.

### What the gateway receives

- **Never:** a AQ token, `X-CC-Project`, `X-CC-Conversation`, `X-CC-Scope`, `X-CC-User-Token`, `X-CC-Assertion`, AQ's
  provider keys. The one exception is the relay hop marker `X-CC-Hop`, sent only when the gateway is also registered
  inbound and a hop key is configured ([relays](#relays-cc--gateway--cc)).
- **Preserved** (an allow-list decided in Rust): Portkey `x-portkey-config`, `-provider`, `-trace-id`, `-metadata`,
  `-cache-force-refresh`, `-cache-namespace`, `-retry-count`, `-forward-headers`, `-span-*`, and `-custom-host` in
  `client` mode only; LiteLLM `x-litellm-tags`, `-timeout`, `-num-retries`, `-spend-logs-metadata`,
  `-enable-message-redaction`; plus the provider headers (`anthropic-version`, `anthropic-beta`, `openai-*`). Any other
  `x-portkey-*` or `x-litellm-*` is dropped and counted (a header AQ does not know cannot route around its decisions).
  In `managed` mode a Portkey `x-portkey-config` is replaced when a config id is registered; otherwise the client's
  must be one config id slug (`A-Z a-z 0-9 _ . : -`, up to 128): an inline JSON config (which names its own provider
  keys and hosts, around the managed key), a repeated header or any other value is refused `400
  gateway_config_not_allowed` before the gateway. Route per family with a config id per family instead.
- **Body:** AQ's usual transforms only; fields it does not govern (`metadata`, `user`, `tags`, `litellm_metadata`) pass
  unchanged.
- **Correlation:** AQ merges `{"cc_request_id": <AQ's request id>}` into Portkey's `x-portkey-metadata` and LiteLLM's
  `x-litellm-spend-logs-metadata` (a JSON object, client keys kept). If the client's value is not a JSON object, is
  repeated, or the merged value would exceed 2 KiB, the header goes unchanged and the request reconciles by fingerprint.
  The client's own trace id is never replaced. Only the opaque request id is sent: no workspace, person or run.

### What the client gets back

In `managed` mode only `x-litellm-call-id`, `x-litellm-model-id`, `x-portkey-trace-id`, `x-portkey-cache-status`,
`x-portkey-retry-attempt-count` and the provider's headers pass. Every other `x-litellm-*` / `x-portkey-*` header
(notably `x-litellm-key-spend`, `x-litellm-key-max-budget` and the cost headers) and the key- or tenant-scoped
`x-ratelimit-*` headers (LiteLLM's `api_key`, `model_per_key`, `team`, `user`, `end_user` and `organization`
descriptors) are dropped: a shared managed key's spend and limits are not one team's business. If the reply filter
cannot decide, every gateway header is dropped (fail closed). In `client` mode everything passes.

A request AQ refuses (tool filter, budget, guard, moderation) never reaches the gateway and leaves no gateway record.
GET and DELETE through the gateway get the same header rules but no hop marker, no correlation merge and no record.

### A fallback model

When the gateway falls back to another model (LiteLLM `fallbacks`, a Portkey config target), AQ records and charges
**the model the client asked for**, not the one that served the request. That can only over-charge, never under-charge;
reconciliation lists the request as `model_mismatch`. Charging the served model is carried to the R4 FinOps work.

## Inbound: AQ behind the gateway

The gateway calls AQ as its provider (`api_base` / `custom_host` = the proxy), authenticating with a **`gateway_key`**:
a `ccwt_` token of the gateway's **service principal**, issued from Account › Gateways (`POST …/{gateway_id}/keys`,
`{workspace_id, name, expires_days?}`) and shown once. The key travels where the gateway puts a provider key: `x-api-key`
on Anthropic-family routes, `Authorization: Bearer` on OpenAI ones.

- **Limits, enforced in code:** a key lives 1 to 90 days (default 30, and no longer than the organization's maximum); a
  gateway holds at most 2 live keys (rotate with overlap: issue the new key, change the gateway, revoke the old one);
  the principal must be the gateway's own service principal and a member of the key's workspace.
- A `gateway_key` is accepted only through its gateway's inbound policy. `source_cidrs`, if set, are checked against the
  socket address (never `X-Forwarded-For`).
- The chain is **`[person, gateway service principal]`**, so every tool, asset and access decision is the intersection of
  both: a gateway can never widen a person's access, and a person cannot use a gateway to exceed the gateway's own grants.
  Runs, usage and budgets attribute to the person's workspace and the person (in `gateway_only`: the key's workspace and
  the gateway's principal).

### Identity modes and what each trusts

| Mode | The person is proven by | You trust | Notes |
|---|---|---|---|
| `gateway_only` (default) | Nobody. Chain `[gateway SP]`, workspace = the key's. | The gateway entirely: whoever it lets through acts as the gateway's principal in that workspace. | The weakest attribution. |
| `user_token` | The person's own AQ token in `X-CC-User-Token`, forwarded end to end (LiteLLM `forward_client_headers_to_llm_api`; Portkey `x-portkey-forward-headers` / the snippet's `forward_headers`), resolved by the existing resolver. It must be a person's workspace token, not a gateway key or a service principal's token. | Not the gateway: a forged identity needs the person's token. | Both gateways. |
| `asserted` | `X-CC-Assertion`, an HMAC signed by AQ's LiteLLM hook with a secret only the gateway holds. | The gateway's operator: whoever controls LiteLLM's user map and key metadata (`cc_workspace`) can assert any mapped person. | **LiteLLM only**: Portkey cannot sign per request, so the combination is refused at registration. |

**There is no unsigned user header.** A bare `X-CC-User`-style header is never read: a gateway that forwards client
headers would let a client forge it. Anything else that looks like an identity is refused with a fixed code and the
request goes nowhere:

| Situation | Answer |
|---|---|
| `gateway_key` of a gateway that is not inbound | `403 gateway_not_inbound` |
| Source address outside `source_cidrs` | `403 gateway_source_not_allowed` |
| `X-CC-User-Token` / `X-CC-Assertion` with a credential that is not a `gateway_key`, or in a mode that does not take it | `403 forwarded_identity_not_permitted` |
| Both headers, or either repeated (any case) | `400 ambiguous_forwarded_identity` |
| Assertion invalid, expired, replayed, for another gateway or workspace | `401 invalid_assertion` (one body; the reason is only counted) |
| Mode needs an identity and none came | `401 forwarded_identity_required` |
| The user token is itself refused | that token's own refusal |
| The gateway's principal is not a member of the workspace | `403 workspace_not_permitted` |
| The resolver, a secret (under 32 bytes counts as unusable) or the nonce store is unavailable, or the core answers anything unexpected | `503 attribution_unavailable` |

Refusals are in the client family's error shape and never echo input.

### The LiteLLM hook (`asserted`)

Load `context_compiler.integrations.litellm_gateway.proxy_handler_instance` in LiteLLM (`litellm_settings.callbacks`)
and set, in LiteLLM's environment: `CC_LITELLM_GATEWAY_ID` (the `gw_…` id), `CC_LITELLM_ASSERTION_SECRET` or
`CC_LITELLM_ASSERTION_SECRET_FILE` (the secret AQ's `assertion_secret_ref` names, at least 32 bytes) and
`CC_LITELLM_USER_MAP` (a JSON file `{"<LiteLLM user_id>": "<AQ principal id>"}`; only mapped users are asserted). The
workspace comes from the LiteLLM key's metadata `cc_workspace`. The hook removes any client-sent `X-CC-Assertion`
first and signs `v1.<payload>.<mac>` over the gateway id, person, workspace, issue time (valid ±60 s) and a random
nonce. Any error leaves no assertion, so AQ refuses the call `forwarded_identity_required`.
**The hook is verified against the repository's LiteLLM fake only, not against a real LiteLLM**: its header placement
(`extra_headers`) follows the reading of LiteLLM's documentation. Check it against your LiteLLM version before relying on it.

### Replay limits

- An assertion's nonce is **single-use per replica**, kept 120 s, at most 100,000 at once; it is taken before the
  decision, so a refused request burns it and two concurrent copies admit one. A full store refuses the request (`503
  attribution_unavailable`) rather than evict an unexpired nonce.
- There is **no shared nonce store across replicas**: a replayed assertion can be accepted once on each other replica
  inside its 60 s window. It re-acts as the same person through the same gateway, whose key the replayer must also hold.
- A relay's hop marker is single-use per replica too (next section).

## Relays (AQ → gateway → AQ)

When the outbound gateway routes back to the same install (the gateway is also registered `inbound`), the outer proxy
adds `X-CC-Hop: v1.<request id>.<issue time>.<HMAC>`, keyed by the hop key (`cc.config.json`: `"hop_key": {"env": NAME}`
or `{"file": PATH}`; the inner proxies read the same setting). An inner proxy that verifies it (±60 s) still runs every
decision, including the budget **check**, but does **not charge**; it records `relay_of = <outer request id>`, and
cost pages and reconciliation leave relay rows out. The request is charged once, by the outer hop.

The gateway must forward `X-CC-Hop` to the inner AQ: LiteLLM with `general_settings.forward_client_headers_to_llm_api:
true`, Portkey with `x-cc-hop` in the target's `forward_headers` (or `x-portkey-forward-headers`). The configuration
snippet of a gateway registered both outbound and inbound includes this; a gateway that drops the header makes every
relay count twice.

A missing, forged, stale, reused or unverifiable marker is ignored and the request is **charged again**: over-count,
never under-count. The marker is single-use per replica, so with N replicas a copied marker can be honoured (not charged)
on up to N − 1 further replicas; a full marker store charges. Without a hop key, Account › Gateways shows "relays will be
counted twice" on such a gateway.

## AQ budgets and gateway budgets

They are separate enforcement points over the same spend, and **neither reads or writes the other**. AQ enforces the
workspace budget on its own ledger; LiteLLM keys and Portkey virtual keys keep their own limits. Nothing is summed, so
nothing is double counted. The recommendation is AQ budgets per workspace and gateway budgets as a backstop set above
them. AQ never imports, syncs or changes a gateway's budget.

## Cost reconciliation

A control-plane job in the dashboard process (`gateway_reconcile.py`, never on the request path, report-only: it never
changes a budget or a decision). One runner per install holds an advisory lock; the dashboard of another replica skips.

- **When:** every **15 minutes** per gateway over the settled window `[last end, now − 10 min)`. The first run covers the
  last 24 hours; one pass covers at most 24 hours, so an outage is caught up over several passes. Also on demand:
  `POST …/{gateway_id}/reconcile` (202, in a thread of its own; `GET` follows it; a second request while one runs answers
  409 `reconcile_running`).
- **Late rows:** each pass also pulls the previous window again, so a gateway row logged up to **25 minutes** late
  (10 min settle + 15 min interval) is stored and matched by the re-examination without changing the earlier window's
  verdict (`late_rows` counts them). A row that appears later than that is never pulled.
- **Where the gateway's figure comes from:** its log API, not the response header. LiteLLM `GET {admin_url}/spend/logs/v2`
  (pages of 1,000; LiteLLM caps its count at 10,000, so past it the job pages on until an empty page, within a 10 min
  deadline per pull; the credential is an admin-capable key, usually the master key); Portkey Log Export (create, start, poll
  up to 10 min, download the signed URL; cost in cents). The reply-header cost is kept only as a provisional figure (absent on
  streams, wrong on LiteLLM cache hits).
- **AQ's side:** `cc_llm_usage` rows of the window (relays excluded), priced with the same table as the pages and
  budgets, in integer micro-dollars. Unit conversions: LiteLLM USD float → micro-dollars (half away from zero), Portkey
  cents × 10,000. A non-USD row is `unpriced`.
- **Matching:** by `cc_request_id` in the gateway's metadata (outbound, where AQ merged it), then by the gateway's call or
  trace id, then by fingerprint (same model family, identical token counts, within ±30 s, unique on both sides). Identical
  requests close together are paired in time order when both sides hold the same number of them (each pair within
  ±30 s; such rows cost the same by construction); unequal counts stay unmatched and are reported, not guessed. Inbound,
  the LiteLLM hook sends LiteLLM's call id (`X-CC-Gateway-Call-Id`), which AQ records, so those requests match by call id;
  otherwise the fingerprint is the normal path. An inbound gateway cache hit never reached AQ: unmatched, it is counted
  as `inbound_cache_hits` and left out of the gateway-side share.
- **Verdict per gateway, direction and window:** `ok` when at least 99% of the rows match on each side **and** the
  matched pairs' AQ total differs from the gateway's by at most **1%**; `drift` otherwise; `unknown` when the pull failed
  (with a fixed code such as `pull_timeout` or `pull_address_refused`; the window is pulled again, unless the code is one
  the same input always gets, such as `pull_too_many_rows`, `export_too_large` or the core's `invalid_cc_rows`: that
  window is settled and the next pass moves on). A request is a
  discrepancy when its difference exceeds both 1% and 2 micro-dollars. Classes (first that applies):

| Class | Meaning |
|---|---|
| `gateway_cache_hit` | The gateway served it from cache. AQ still charges it (conservative); the class lists the over-charge and keeps it out of the 1% total. |
| `unpriced` | A model or currency AQ has no price for; excluded from the difference and reported. |
| `model_mismatch` | The gateway logged another model (a fallback). |
| `token_mismatch` | The token counts differ. |
| `price_mismatch` | Same tokens, different price (the gateway's contract or table moved). |

  Beyond these, unmatched requests are counted (`unmatched_cc`, `unmatched_gateway`) and `outside_cc` rows are reported as a
  count and left out of the verdict. `outside_cc` exists only for a **managed, outbound-only LiteLLM** gateway: a log row
  with no trusted `cc_request_id` that is not under one of AQ's managed keys (by key hash) did not come from AQ. Portkey's
  export carries no key field, so Portkey rows are never `outside_cc`: traffic that did not go through AQ shows as
  unmatched gateway rows and can turn a window `drift`. A gateway registered inbound as well is not marked either (its
  calls to AQ use its clients' keys). If a managed key is shared with other clients (for instance the LiteLLM master key),
  their calls are not `outside_cc` either. Give AQ a gateway key (or virtual key) of its own, and keep the log credential
  a separate one.
- **Seeing it:** Account › Cost › Reconciliation (`GET /api/account/cost/reconciliation?window=` and
  `…/{gateway_id}`): per gateway and direction, AQ $, gateway $, difference %, matched and unmatched counts, a badge,
  class counts and the discrepancy list. Runs are capped per gateway (the answer says `truncated`).

### What is pulled, and what is kept

A Rust parser keeps an allow-list per row: ids, model, token counts (cache included), cost, currency, cache flag and
timestamps, plus `metadata.cc_request_id`. Messages, responses, other metadata, user ids, key aliases and key hashes are
dropped before Python sees a row (the LiteLLM key hash is compared in Rust and never output). A response is read to at
most 64 MiB per page or export, with a 5 s connect and a 60 s read limit under one overall deadline.

**Portkey notes.** An export holds at most 50,000 rows: AQ creates an export to learn the count; if it reaches the cap
the window is halved until every export is under it. Those counting exports are **never started and stay as `draft`
exports in the Portkey account** (AQ has no call to remove them), and a failed or timed-out export stays too. The signed
download URL is fetched without any credential, and must itself pass the same address rules, so with
`CC_GATEWAY_ALLOWED_HOSTS` set the allow-list must **include the download host** (the object storage Portkey signs for) or the
pull fails `pull_address_refused`. Portkey's export has no cache-status field: AQ uses its own record of the reply header
`x-portkey-cache-status` for `gateway_cache_hit`.

## Settings

| Setting | Meaning |
|---|---|
| `CC_GW_SECRET_<NAME>` | A secret a reference names (`env:CC_GW_SECRET_<NAME>`). |
| `CC_GATEWAY_SECRETS_DIR` | Directory for `file:` references. |
| `CC_GATEWAY_ALLOWED_HOSTS` | Host suffixes (each with a leading dot) a gateway URL, `admin_url` and a Portkey download host must end with. Unset: any `https` host. |
| `CC_GATEWAY_ALLOW_LOOPBACK_HTTP` | `1`: loopback `http` gateways (tests, demo only). |
| `cc.config.json` `"hop_key"` | `{"env": NAME}` or `{"file": PATH}`: the relay hop key. |
| `CC_LITELLM_GATEWAY_ID`, `CC_LITELLM_ASSERTION_SECRET` / `_FILE`, `CC_LITELLM_USER_MAP` | In LiteLLM's environment, for the `asserted` hook. |

## Records

- `cc_gateways`, `cc_gateway_workspace_keys`, `cc_gateway_keys` (the registration: references by name, never a value, and
  the link from a key token to its gateway), `cc_request_gateways` (one row per request that went through a registered
  gateway: ids, the correlation kind, the provisional cost, the cache-hit flag, `relay_of`, written off the request path),
  `cc_gateway_costs` (the allow-listed gateway rows) and `cc_gateway_reconciliations` (one run per gateway, direction and
  window). All are content-free ([data-map.md](data-map.md)).
- The request records, the gateway costs and the reconciliation runs are kept **90 days**, whatever the general retention
  setting.
- Every request has a decision record in the trace (`decision_summary`): the canonical JSON of what AQ decided (the person,
  workspace, project, allowed and withheld tool keys with reasons, budget action, guard and moderation rule ids, forwarded or
  not), without the identity method, timings or ids. It is byte-identical for the same decisions on the direct, outbound and
  inbound paths. `/__cc_status.gateways` shows the profile, the inbound gateways, refusals by reason, dropped-header counts
  and hop-marker counts; it holds no secret, header value or content.

## Limits

- **Shared mode only; one trust domain per install; one outbound gateway; its row belongs to `org_default`.**
- LiteLLM and Portkey only. Kong and the Databricks AI gateway, importing or syncing gateway budgets, negotiated or custom
  prices (AQ prices with its own table, so a discounted contract shows as `price_mismatch`), currencies other than USD, and
  an in-gateway enforcement callback are not built. A gateway that translates request bodies between provider formats is
  fine for the decisions as long as it keeps tool names; AQ does not guarantee the translation.
- Streams carry no cost header, so their provisional cost is empty; reconciliation does not need it.
- Verified against the repository's fakes, which follow the gateways' documentation as of 2026-10-22, **not against real
  gateways**: the LiteLLM hook, LiteLLM's usage-object key names for cache tokens, the `-original` cost header
  behaviour (from LiteLLM issues, not a documentation page), Portkey's cache-status values and its poll and start bodies
  (undocumented).
- In `client` mode a custom LiteLLM key header named `x-litellm-*` is dropped by the allow-list.
- Reconciliation shows only what the gateway logged: a LiteLLM that stores prompts in its spend logs keeps doing so (AQ does
  not import them), and a log that narrows `spend_logs_metadata_fields` can remove the usage object AQ needs for cache tokens.

## Checks

`python demo/c3/gateway_integration.py` (demo 6; ends with `PASS: gateway integration`) runs LiteLLM outbound and Portkey
inbound over the fakes with two workspaces: headers and secrets, refused tools, byte-identical decision JSON, forged
assertions, reconciliation `ok` and `drift`, and a relay charged once. The tests are `test_gateway_corpus.py` (twenty
requests over six paths), `test_proxy_gateway_outbound.py`, `test_proxy_gateway_inbound.py`, `test_gateway_reconcile_pg.py`,
`test_gateway_api_pg.py`, `test_gateway_store_pg.py`, `test_litellm_gateway_hook.py` and the Rust conformance suites
(`crates/cc-identity/tests/conformance/gateway`, `crates/cc-rules`).
