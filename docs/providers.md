# Model providers

Which model providers AgentQila governs, how a call is matched to one, and how to add yours. Read this when you
ask: "are my calls to DeepSeek / Groq / Azure OpenAI governed, is the cost right, and what happens to a host you do not
know?"

## What you get

| Question | Answer |
|---|---|
| Are calls to these providers governed like OpenAI and Anthropic? | Yes for every provider in the table below that speaks the OpenAI Chat Completions or Anthropic Messages wire format. The same decisions run (scan, redact, moderation, guard, tool gate, budget, compression); they depend on the request content, not on the provider. |
| What if the host is not in the table? | The call is **refused** `unsupported_provider` (HTTP 400) and never sent. It is never treated as OpenAI. |
| Can a provider entry weaken a control? | No. A profile says how to *read and price* a provider. It has no field for scan, redaction, moderation, guard, tool gate or budget, and a file that names one is refused as a whole. |
| Does adding a compatible provider need a release? | No. One profile row in a file. |
| Does anything change for Anthropic and OpenAI users? | No. Goldens and conformance fixtures are byte-identical. |

Three further families are built, each with its own wire format and none of them OpenAI-compatible:

- **Cohere** (`cohere_chat`, `/v2/chat`): governed in the embedded runtime (`cohere` / `cohere-ai` clients); see "Cohere" below.
- **AWS Bedrock** (`bedrock_converse`, Converse and ConverseStream, P2): governed in the embedded runtime at the SDK
  method, **not** through the proxy (see "AWS Bedrock" below).
- **Google Gemini** (`gemini`, `generateContent` and `streamGenerateContent`, Gemini API and Vertex AI, P1): governed in
  the embedded runtime, **not** through the proxy (see "Google Gemini" below).

No family is reserved any more: a profile may name any of `anthropic`, `openai_chat`, `openai_responses`,
`cohere_chat`, `bedrock_converse` or `gemini`.

## Supported providers

`verified` means the base URL, the auth header and the usage fields were each checked against the provider's public
documentation on 2026-11-02 (or, for Anthropic and OpenAI, by running traffic through the product since the first
release). `claimed` means at least one of those could not be confirmed and the row stands on the documentation read
plus knowledge of the provider's published compatibility guide. **No row has been exercised against a live provider
API in this environment** (no keys): every provider is tested against a fake upstream that mimics the documented wire
format. Treat `claimed` rows as "should work; tell us if it does not".

| Profile id | Host(s) | Family | Auth | Status | What was and was not confirmed; known deviations |
|---|---|---|---|---|---|
| `anthropic` | `api.anthropic.com` | `anthropic` | `x-api-key` | verified | exists; needs `anthropic-version` |
| `openai` | `api.openai.com` | `openai_chat` (Responses by path) | Bearer | verified | exists |
| `azure_openai` | `*.openai.azure.com`, `*.cognitiveservices.azure.com`, `*.services.ai.azure.com` | `openai_chat` | `api-key` (Entra: Bearer) | claimed | `api-key` header, `*.openai.azure.com` host and `api-version` query read in Microsoft's reference; the usage fields and the two other host suffixes not. The model is the deployment name in the URL; replies carry `content_filter_results` |
| `xai` | `api.x.ai` | `openai_chat` | Bearer | claimed | base URL and auth read on the Responses reference; chat-completions usage field names not shown there. No penalties; extra `search_parameters`, `min_p`, `top_k` |
| `deepseek` | `api.deepseek.com` | `openai_chat` | Bearer | claimed | usage read (cache hit and miss fields, `reasoning_content`); base URL and auth header not stated on the page read. Required or named `tool_choice` is a 400 in thinking mode |
| `mistral` | `api.mistral.ai` | `openai_chat` | Bearer | claimed | URL and auth read; usage fields not shown. `safe_prompt`, `random_seed`, `tool_choice: any` |
| `meta_llama` | `api.llama.com` (`/compat/v1`) | `openai_chat` | Bearer | claimed | the documentation page could not be fetched; everything from memory of the compatibility guide |
| `groq` | `api.groq.com` (`/openai/v1`) | `openai_chat` | Bearer | claimed | URL and auth read; no usage section. `logprobs`, `logit_bias`, `name` are 400; `n` must be 1 |
| `together` | `api.together.ai`, `us-api.together.ai`, `api.together.xyz` | `openai_chat` | Bearer | verified | URL, auth and usage read. `cached_tokens` is nested for reasoning models and top-level for some others (both read); namespaced model ids |
| `fireworks` | `api.fireworks.ai` (`/inference/v1`) | `openai_chat` | Bearer | claimed | URL and auth read; the cached-token field was not found. `max_tokens` is silently lowered to fit |
| `perplexity` | `api.perplexity.ai` | `openai_chat` | Bearer | claimed | URL and auth read; usage not shown; the newer Agent API is a different shape and is not read by this family |
| `qwen` | `dashscope.aliyuncs.com`, `dashscope-intl.aliyuncs.com`, `dashscope-us.aliyuncs.com`, `*.maas.aliyuncs.com` | `openai_chat` | Bearer | claimed | region-bound keys, workspace hosts; no cached-token field found |
| `openrouter` | `openrouter.ai` (`/api/v1`) | `openai_chat` | Bearer | verified | URL, auth and usage read, including `cache_write_tokens` and the provider-reported `cost`. Fallback can change the answering model |
| `ollama` | `localhost:11434`, `127.0.0.1:11434`, `ollama.com` | `openai_chat` | Bearer (ignored locally) | claimed | default port and cloud URL read; no cached tokens reported |
| `vllm` | `localhost:8000`, `127.0.0.1:8000` | `openai_chat` | Bearer (`--api-key`) | claimed | the docs page read did not state the port, key flag or usage fields. A server on another host needs your own profile |

Cost: usage is read per provider's own field names and converted to one normalised row (input, cache read, cache write,
output). **No built-in profile ships prices**: a model with no price is shown as unpriced, never $0. Add prices in
your profile (below); built-in price data for the new providers is task P4.

## Hosts that are not providers

A host that cannot leave your machine is **local**, not unknown: `localhost`, `127.0.0.0/8`, `::1`, `*.localhost`, and
the reserved test names `*.test`, `*.invalid`, `*.example`. A local host that matches no profile is forwarded as it
always was (the family comes from the request path). That keeps fake upstreams and local development working; it does
not open the network, because such a name cannot route off the machine.

Everything else that matches no enabled profile is refused: an unlisted gateway (LiteLLM, Portkey, a corporate proxy), a
lookalike (`api.openai.com.evil.net`, a trusted name placed before an `@` in the URL), a bare IP address, an unparsable target.
Add the gateway's host as a profile (its family is whatever the gateway speaks, usually `openai_chat`).

## Add or override a provider

Set `CC_PROVIDERS_FILE` to a JSON or YAML file and restart the process (the proxy, or the application using the
embedded runtime). Rows are added to the built-in table; a row with a built-in `id` replaces it.

```yaml
schema: cc.providers/1
profiles:
  - id: acme                      # [a-z][a-z0-9_]{0,39}, unique
    family: openai_chat           # anthropic | openai_chat | openai_responses | cohere_chat | bedrock_converse | gemini
    hosts: [llm.acme.corp, "*.acme-llm.net", "localhost:9000"]   # exact host, host:port, or *.suffix (2+ labels)
    base_path: /v1                # informational
    auth: {kind: bearer}          # bearer | header (+ header: api-key) | sdk_signed
    usage:                        # dotted paths into the reply's usage object; the first present one wins
      input: [prompt_tokens]
      output: [completion_tokens]
      cache_read: [prompt_tokens_details.cached_tokens]
      cache_write: []
      input_includes_cache: true  # true: input already contains the cache read (OpenAI shape)
    pricing:                      # USD per million tokens, by model-id prefix
      acme-large: {input: 1.0, output: 4.0, cache_read: 0.1}
    models: [{prefix: acme-, tier: standard}]
    limits: {max_body_bytes: 8388608, streaming: true}
    enabled: true                 # false switches the provider off: its hosts are refused `provider_disabled`
```

What is refused at load, as a whole file (the previous good table stays in force and nothing is half-applied):

| Code | Cause |
|---|---|
| `unparseable`, `bad_schema`, `bad_shape`, `file_too_large`, `file_unreadable`, `too_many_profiles` | the file itself |
| `unknown_family`, `family_not_available` | the family does not exist (`family_not_available` is kept for a family that is listed but not built yet; none is today) |
| `family_change_refused` | overriding a built-in id with another family |
| `host_not_listed`, `invalid_host`, `host_too_broad`, `host_conflict` | no host, a malformed host, `*.com`, or a host another enabled profile already owns (an operator row cannot take `api.openai.com` for a different id) |
| `invalid_id`, `duplicate_id` | id syntax, or two rows with one id |
| `invalid_auth`, `invalid_usage`, `invalid_pricing`, `invalid_models`, `invalid_capabilities`, `invalid_limits`, `invalid_verified`, `invalid_notes`, `invalid_base_path`, `invalid_name` | a field fails its check (negative, non-finite or absurd price included) |
| `invalid_profile`, `unknown_field` | a field the schema does not have |
| `control_disable_attempt` | any key named like a control (`scan`, `redact`, `pii`, `moderation`, `guard`, `tool_gate`, `budget`, `compression`, `policy`, `bypass`, ...) at any depth |

The result of a load is a content-free audit: `{"ok", "profiles", "added", "overridden", "issues": [{"code", "index",
"profile", "field"}]}`. It never carries a value from the file, and an id is echoed only when it is well formed.

Python: `context_compiler.provider_profiles` (`load`, `load_file`, `effective`, `audit`, `check`). Node: the addon
functions `providersLoad`, `providersLoadFile`, `providersEffective`, `providersAudit`, `providersCheck`,
`providersDetect`. Both are thin: validation, merge and detection are `cc-policy::providers` in Rust.

At startup a bad `CC_PROVIDERS_FILE` leaves the built-in table in force and the proxy logs only that the file was
refused; read `audit()` for the codes.

## Where the check runs

| Where | Behaviour |
|---|---|
| Proxy | `CC_UPSTREAM` must resolve to a listed provider or a local host, else every forwarded route is refused 400 `unsupported_provider` and a startup warning says so. The upstream is never contacted. |
| Embedded runtime (Python and Node) | The URL each wrapped call goes to is checked in `begin`, before any admission; refusal is `unsupported_provider` (400) in the client's own error shape. An SDK client pointed at a gateway needs the gateway's host as a profile. |
| Not yet | The org-level setting for shared mode and the dashboard's read-only provider table are task P4. |

## Several upstreams in one proxy (`CC_UPSTREAMS_FILE`)

ChatGPT account routing (S8): enable the optional `chatgpt` row below to send Codex Responses and compaction to the account backend. It accepts only the client's own sign-in bearer and account header, never an install key or named reference. Other clients keep their family defaults. Workspace-token mode and WebSocket upgrades are refused for this route. Account usage is always unpriced. The launcher now defaults to the shared port 8760; see [Codex setup and limits](codex.md). Direct account backends remain refused in legacy single-upstream and embedded modes.

One proxy process can serve Claude Code (`/v1/messages`) and Codex (`/v1/responses`) at the same time, each sent to
its own provider. The upstreams are an allow-list in install config, never chosen by the client.

```json
{"upstreams": [
  {"id": "anthropic", "base": "https://api.anthropic.com", "family": "anthropic", "default_for": ["anthropic"]},
  {"id": "openai", "base": "https://api.openai.com", "family": "openai_responses",
   "default_for": ["openai_responses", "openai_chat"], "key": {"env": "OPENAI_API_KEY"}},
  {"id": "chatgpt", "base": "https://chatgpt.com/backend-api/codex", "family": "openai_responses", "enabled": false}
]}
```

| Field | Meaning |
|---|---|
| `id` | `[a-z][a-z0-9_]{0,39}`, unique. A client profile's `upstream` names it. |
| `base` | `https://host[:port][/path]`. No user info, query or fragment. `http://` only for `127.0.0.1`/`localhost` with `CC_SANDBOX=1`. A path replaces the client's `/v1` prefix (`/v1/responses` to `/backend-api/codex/responses`). |
| `family` | `anthropic`, `openai_responses` or `openai_chat`: the requests this row speaks. |
| `default_for` | Path families this row serves when the client profile names no upstream; at most one row per family. Same wire API as `family` only. |
| `enabled` | `false` lists the row but refuses it (`provider_disabled`). |
| `key` | `{"env": NAME}` or `{"file": PATH}`: the install key for this upstream. Absent: `ANTHROPIC_API_KEY` for an anthropic row, `OPENAI_API_KEY` for an OpenAI row (or `cc.config.json` `provider_keys`). A literal key is refused `secret_in_config`. |
| `refs` | `{"name": {"env": NAME}}`: credentials a profile's `auth: "ref:name"` may use, for this upstream only. |
| `timeouts` | `connect`, `header`, `idle`, `overall` in seconds; absent ones use `CC_UPSTREAM_*`. |
| `prompt` | Optional registry prompt, `name@label` or `name:vN` (the `X-AQ-Prompt` grammar). Every request routed to the row gets that prompt as its system-text prefix, as if the client sent the header; a different `X-AQ-Prompt` on the request is 400 `prompt_conflict`. A bad value refuses the table (`bad_prompt`). See docs/prompt-registry.md. |

How a request is routed:

1. The path names the family: `/v1/messages*` anthropic, `/v1/responses*` and `/v1/conversations*` openai_responses,
   `/v1/chat/completions` (and the other OpenAI paths) openai_chat.
2. The client profile (route and User-Agent, `docs/client-profiles.md`) names an `upstream`, or none: the family's
   default row.
3. The row must serve that family, be enabled and pass the provider check above (and the capabilities); else the
   request is refused 400 (`unsupported_provider`, `provider_disabled`, `provider_excluded`) before its body is read.
   A `/v1/messages` call never reaches an OpenAI row, whatever a profile says.
4. Besides the path, only the User-Agent counts, and only by choosing the client profile (and so the profile's row).
   Not `Host`, not an absolute-URI request line (refused 400 `unsupported_path`), not a header naming an upstream,
   not the query string, not the body's `model`.
5. A path both providers have (`/v1/models`, `/v1/files`) goes to the family of the profile its User-Agent names
   (Codex to the OpenAI row, Claude Code to the anthropic row), else to the anthropic default. Here the User-Agent
   chooses the row.
6. A path must start with `/v1/` and must not hold `//`, a backslash, a dot segment or an encoded dot, slash or
   backslash (`%2e`, `%2f`, `%5c`); anything else is refused 400 `unsupported_path`, so a base path is never escaped.

Credentials with a table:

- The profile's `auth` decides (docs/client-profiles.md). A `proxy_key` profile hands the routed row's install key to
  any client that can send that profile's User-Agent on its route: by design, the User-Agent is not authentication.
- A request with a AQ workspace token ignores a profile's `ref:` and always gets the routed row's install key.
- Shared mode: there is no per-workspace upstream registration in this release. Every token holder reaches every
  enabled row with that row's install key; the proxy logs a warning at startup when a shared-mode table has more than
  one row. A row whose host is a registered gateway's host is refused `gateway_host`.
- Row hosts must be public: private, loopback, link-local (cloud metadata), CGNAT and unspecified addresses and the
  `localhost` / metadata names are refused `private_host` (loopback only for the sandbox). A key file larger than
  16 KiB is not read. A refused table also fails `/__cc_ready` (`upstreams_file_invalid`) and shows its issue codes
  in `/__cc_status` `upstreams.issues`.

A row whose base fails the provider check is refused and the others still serve. A file that fails validation
(unknown field, literal secret, plain `http://`, two defaults for one family, ...) fails closed: every forwarded
request is refused 400 `upstreams_file_invalid`, and the startup log names the codes (never values).

Operations notes:

- `/__cc_ready` answering 503 with `upstreams_file_invalid` is a configuration error in `CC_UPSTREAMS_FILE`: fix
  the file and restart. A deploy or post-restart check must never retry or roll back blindly on it. A single row
  refused (provider check, capabilities, `gateway_host`) does not fail readiness; `/__cc_status` `upstreams`
  reports it under `upstream_rows_refused` (count and reasons).
- Shared mode checks every routed request against the gateway registry (cached like the gateway profile): a gateway
  registered later on a row's host stops that row at once (400 `gateway_host`); a registry that cannot be read
  refuses that request only (503 `gateway_registry_unavailable`).
- Each row has a circuit breaker (`CC_UPSTREAM_CIRCUIT_FAILURES`, default 5 consecutive connect errors, header
  timeouts or 5xx; `CC_UPSTREAM_CIRCUIT_OPEN_S`, default 30 s; 0 failures turns it off). Open: requests to that row
  are answered 503 `upstream_unavailable` with `Retry-After` at once, never sent to another row; then one probe
  request decides. The state per row is in `/__cc_status` `upstreams` and on the dashboard's Data sources panel.
  No breaker without a table.
- Usage rows of routed calls carry `upstream_id` and `unpriced`; a model the price table does not list for that
  provider costs 0 and is shown unpriced, never charged a default price.
- Deploy order: the proxy applies the schema (the `upstream_id` / `unpriced` columns) at start; the dashboard reads
  once per process whether `unpriced` exists. Restart the dashboard after the proxy (or the schema step) so spend
  honours the column.
- In every mode (also without a table) a run's recorded cost is 0 for a model the price table does not know; spend
  views count it as unpriced. `cc-dashboard --reprice-runs` gives the same figures.
- The row id `anthropic` keeps the pre-table conversation keys and run ids only on api.anthropic.com; on any other
  host it is scoped like every other row.

Without `CC_UPSTREAMS_FILE` the routing does not change: `CC_UPSTREAM` is the single upstream for every path, with
today's credential rules. What does change in every mode (this release):

- Hop-by-hop headers are no longer forwarded: `Connection` and the headers it names (never a credential or content
  header), `Keep-Alive`, `Proxy-Authorization`, `Proxy-Connection`, `TE`, `Trailer`, `Transfer-Encoding`, `Upgrade`,
  `HTTP2-Settings`.
- `Upgrade`: an `h2c` upgrade is ignored as before (the headers are stripped and HTTP/1.1 is served); any other
  upgrade (WebSocket) is refused 400 `unsupported_transport`.
- 3xx: only a table row's 3xx becomes 502 `upstream_redirect` (never followed). Without a table a 3xx is relayed as
  before, and in every mode a 304, or a 3xx to the client's own conditional (`If-*`) request, is relayed untouched.

## How the next provider is added (for maintainers)

| Provider speaks | Work |
|---|---|
| a family the core reads (OpenAI-compatible, Anthropic Messages) | one profile row (built-in: `crates/cc-policy/data/providers.json`; yours: `CC_PROVIDERS_FILE`). No Rust change. |
| its own wire format | one Rust module in `cc-shape` implementing the family's functions, a row in `cc-policy::providers::FAMILIES` (set `implemented: true`), the tool-gate shape, and the SDK wrapper. `crates/cc-embed/tests/provider_families.rs` fails until the three agree. |

Tests: `crates/cc-policy/tests/conformance.rs` (Rust), `python/tests/test_provider_profiles.py` (Python),
`sdk/nodejs/test/providers-conformance.test.js` (Node), all reading `python/tests/fixtures/provider_profiles.json`.

## AWS Bedrock

Bedrock calls are SigV4-signed by the caller over the request's host, path and body. Two consequences:

- **Embedded runtime: governed.** `Runtime.wrap(client)` on a boto3 `bedrock-runtime` client (Python) or an
  `@aws-sdk/client-bedrock-runtime` client (Node, `BedrockRuntimeClient` or `BedrockRuntime`) governs `converse` /
  `converse_stream` (`ConverseCommand` / `ConverseStreamCommand`) at the SDK method, before anything is serialised or
  signed, so a redacted body is signed as the SDK normally signs it. The same decisions run as for OpenAI and Anthropic
  (scan, redact, moderation, guard, tool gate, budget; compression is not applied to Bedrock bodies); the model is read from `modelId`, usage from
  `usage` (`inputTokens`, `outputTokens`, `cacheReadInputTokens`, `cacheWriteInputTokens`). A refusal is the SDK's own
  error (`ClientError` / `ValidationException`, ...) and also a `Refused` / `RefusedError`; nothing is sent. Every other
  operation (`invoke_model`, `invoke_model_with_response_stream`, `apply_guardrail`, async invoke, ...) is refused
  `unsupported_path`.
- **Proxy: refused.** A proxy whose `CC_UPSTREAM` is a Bedrock host refuses every request 400 `unsupported_provider`
  with a message naming the embedded runtime; nothing is sent. The proxy cannot forward a body it changed (the signature
  would not match) and will not hold AWS credentials to sign for the caller.

## Cohere

`cohere_chat` is Cohere's v2 chat (`/v2/chat`, `/v2/chat` with `stream: true`). `Runtime.wrap(client)` governs a Python
`cohere.ClientV2` / `AsyncClientV2` and a Node `cohere-ai` `CohereClientV2`. The same decisions run as for OpenAI and Anthropic. Usage is read from `billed_units` (what is
charged), falling back to `tokens`. Every other Cohere path is refused `unsupported_path`. A refusal is the SDK's own
status error (body `{"message": ...}`) and also a `Refused` / `RefusedError`.

## Google Gemini

`gemini` covers the Gemini API (`generativelanguage.googleapis.com`, `/v1beta/models/{model}:generateContent`) and
Vertex AI Gemini publisher models (`vertex_gemini`).

- **Embedded runtime: governed.** `Runtime.wrap(client)` on a Python `google.genai.Client` (sync and `client.aio`) or a
  Node `@google/genai` `GoogleGenAI` governs `generateContent`, `generateContentStream` and `countTokens`: scan, redact,
  moderation, vault, guard, tool gate and budget run on every text slot, call argument and function response, and a
  stream is held back per candidate so a secret split across chunks does not get out. The model is read from the URL
  path; usage is read from `usageMetadata` (cached tokens are part of `promptTokenCount`, thought tokens are billed as
  output). A refusal is the SDK's own `ClientError` / `ApiError` in Gemini's error shape and also a `Refused` /
  `RefusedError`. Any other operation (embeddings, caches, files, tunings, batches, `live.connect`) is refused
  `unsupported_path`; a client on a transport the runtime cannot see (aiohttp, Vertex mTLS) is refused
  `unsupported_transport`.
- **Proxy: refused.** A Gemini route is refused 400 `unsupported_path` in Gemini's error shape, before the body is read;
  nothing is sent. Use the embedded runtime for Gemini.
