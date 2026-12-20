# The embedded SDK: governance inside your application

An application can run AgentQila's request-path decisions in its own process, around the provider SDK call,
with no proxy hop. The control plane (the dashboard) still decides who the caller is, compiles the policy, holds the
budget and stores the records; the application checks each call against a signed policy it has fetched, and uploads
content-free records afterwards. This page is the guide: when to choose it, how to turn it on, the API for Python
and Node, what happens when something fails, how budgets work, what leaves the process and what a tampered application
can do. The security model is in [security.md](security.md#embedded-sdk-shared-mode) and the boundary in
[trust-boundaries.md](trust-boundaries.md#3d-application-embedded-sdk--control-plane-shared-mode).
Agent frameworks (LangChain and LangGraph, the OpenAI Agents SDK, the Claude Agent SDK, the Vercel AI SDK, Strands) have
a one-call setup built on this runtime, with a check at the moment each tool runs:
[framework-middleware.md](framework-middleware.md). A decision guide across proxy, embedded and both, with a per-framework
and per-provider table and the feature matrix: [where-to-run.md](where-to-run.md).

For runnable nine-role workflows across ten real framework SDKs, native Google ADK / Microsoft Agent Framework /
AWS Strands / CrewAI orchestration, native cloud protocol fixtures and Langfuse readback checks, see the
deep framework integration lab. Scripted integration evidence and live
provider quality evidence are reported separately.

Shared mode only. In local mode (no `CC_URL`, no credential) nothing is created and `cc_wrap`, `context_compiler.auto`
and every existing wrapper behave exactly as before.

## Embedded or proxy?

| | Proxy | Embedded SDK |
|---|---|---|
| Where decisions run | In the proxy process, one hop away | In your application's process |
| Provider key | The operator's, held by the proxy; the application never has one | **The application's own**: the app calls the provider itself |
| Enforcement against the application's owner | Yes: the app cannot reach the provider except through the proxy | **No**: code in the process can skip the SDK (see "What a tampered application can do") |
| Added latency | A network hop | None on the call path once a bundle is cached |
| Works when the control plane is down | The proxy's own failure modes | Until the held bundle expires (30 to 300 s), then calls are refused |
| Languages | Any client | Python and Node, with the `anthropic` and `openai` SDKs |

Use the proxy when the application's owner must be held to the rules (a team that must not be able to bypass a tool
filter or a budget), when the application is not Python or Node, or when you cannot give the application a bundle
fetch path. Use the embedded SDK when the application is yours, the latency of a hop matters, and you want the
organization's policy, attribution and budgets applied where the call is made. The two can run side by side in one
install and one workspace.

Embedded is **off by default**. An org admin turns it on per workspace.

## Turn it on

1. **Signing key (operator, once).** The dashboard signs bundles and leases with an Ed25519 key. Create one:
   `agentqila runtime-key init` writes `<CC_RUNTIME_SECRETS_DIR>/runtime-<name>.key` owner-only (it never
   prints the seed) and prints the `CC_RUNTIME_SIGNING_KEY=file:<path>` line. Set `CC_RUNTIME_SECRETS_DIR`,
   `CC_RUNTIME_SIGNING_KEY` and `CC_RUNTIME_ISSUER` (a name for this install; the default is `inst_default`, so set
   it) on the dashboard and restart it. Without a usable key every `/api/runtime/*` route answers
   `503 runtime_not_configured` and the SDK refuses calls. Two references may be listed, comma separated: the first
   signs, both are published. **Changing the key list needs a dashboard restart**; the key is read at start.
2. **Settings the proxy reads from its own environment** (`CC_VAULT`, `CC_VAULT_KEY`, `CC_VAULT_TYPES`,
   `CC_MODERATION_FAIL`, `CC_PROXY_URL`) are read by the dashboard too when it compiles a bundle. **Configure the
   dashboard and the proxy alike**, or a bundle will differ from the proxy's decisions. `CC_MODERATION=0` and
   `CC_PROXY_GUARD=0` cannot be expressed in a bundle: embedded then moderates and guards where such a proxy does not,
   which fails closed.
3. **Placement (org admin, per workspace).** Account > Workspaces > (workspace) > Runtime, or
   `PUT /api/account/workspaces/{id}/runtime`. `proxy_only` (the default) refuses every embedded call
   (`embedded_not_permitted`). `proxy_or_embedded` lets applications fetch a bundle. The same page sets the bundle
   lifetime (30 to 300 s, default 120) and the largest budget lease (default $2) and lists the embedded hosts by their
   random host id (one per process and workspace; no machine name, address or operating-system process id). A change
   is audited (`runtime.set`) and moves the epoch, so running applications see it within about 15 seconds.
4. **An identity for the application.** Normally a service principal (Account > Identity), made a member of the
   workspace. Issue it a workspace token, or give the application its client id and secret.
5. **The application** needs `CC_URL` (the dashboard's address, `https://` only) and a credential, and its own provider
   key. Pin the install's keys with `agentqila login` (it writes `runtime.url`, `runtime.iss` and
   `runtime.key_pins` to `~/.cc.config.json`) or let the SDK fetch them from `/api/runtime/keys` over HTTPS.

## Credentials

In this order: the `credential=` argument; `CC_TOKEN` (a `ccwt_` user or service-principal token); `CC_CLIENT_ID` +
`CC_CLIENT_SECRET` + `CC_WORKSPACE` (a service principal's client credentials, exchanged at `/oauth/token` for a
15-minute token refreshed at two thirds of its life in the background); the file `agentqila login` wrote. A
token is never logged, never uploaded and never written to the disk cache. The provider key is always the
application's own; AgentQila never sends one to the SDK.

## Python

```python
import anthropic
from context_compiler.embedded import Runtime

rt = Runtime.from_env()                          # CC_URL + CC_TOKEN (None in local mode)
client = rt.wrap(anthropic.Anthropic())          # also AsyncAnthropic, openai.OpenAI, openai.AsyncOpenAI

reply = client.messages.create(model="claude-sonnet-4-5", max_tokens=256,
                               messages=[{"role": "user", "content": "Hello"}])

with rt.acting_as(user_token=person_token, project="prj_..."):   # on behalf of a person
    client.messages.create(...)

@rt.governed(project="prj_...")                  # a decorator for sync and async functions
def handler(): ...

rt.status()                                      # bundle ages, lease state, queue depths, errors by code; no secret
rt.close()                                       # drains (about 5 s, see below) and settles leases; also at exit
```

`Runtime(url, credential, workspace=None, *, disk_cache=False, ttl_cap=300, keys=None, iss=None)` builds one directly.
`rt.wrap(client)` returns the same client with `messages.create`, `messages.stream`, `chat.completions.create` and every
other request path governed (whole replies, `stream=True`, the `messages.stream` context manager, raw and streaming
response wrappers); a path the core does not govern is refused `unsupported_path`, never sent. `cc_wrap(client,
runtime=rt)` routes the existing wrapper through it, and `context_compiler.auto` with `CC_RUNTIME=embedded` patches the
four client constructors with the runtime from `Runtime.from_env()`. If only the URL or only the credential is set, the
import raises rather than falling back to local mode. Python and Node compress Anthropic messages and OpenAI chat requests at the bundle's level
(2, as the proxy does) between the checks and the call, through the same Rust walker, so both forward the same bytes.

## Node

```js
const Anthropic = require('@anthropic-ai/sdk')
const { Runtime } = require('context-compiler/embedded')

const rt = await Runtime.fromEnv()               // CC_URL + CC_TOKEN (null in local mode)
const client = rt.wrap(new Anthropic())          // also new OpenAI()

await client.messages.create({ model: 'claude-sonnet-4-5', max_tokens: 256, messages: [{ role: 'user', content: 'Hello' }] })

await rt.actingAs({ userToken: personToken, project: 'prj_...' }, () => client.messages.create({ /* ... */ }))
const handler = rt.governed(fn, { project: 'prj_...' })

rt.status()
await rt.close()
```

`Runtime.open({ url, credential, workspace, diskCache, ttlCap, keys, iss })` builds one directly. `@anthropic-ai/sdk`
and `openai` are optional peer dependencies; TypeScript types are in `embedded.d.ts`. Timers are `unref()`'d. The runtime
flushes and closes on `close()` and on `beforeExit`, so a process that ends without closing it still uploads its last
records (best effort, within the close bound below). Node compresses like Python (the Rust `compressBody`, between `pre` and `admit`); `/v1/messages` calls record the step
`compression: compressed`, `unchanged` or `not_available` (level 0 or a failure, which forwards the guarded body
uncompressed); decisions are unchanged.

## Responses API

`client.responses.create`, `.stream`, `.retrieve`, input items, cancel and delete, and the Conversations API, are governed
in Python and Node like the proxy: secret scan, PII vault, moderation, compression, stream holdback, runs and cost. The
adapters map `/responses` and `/conversations` paths behind any base-URL prefix. The embedded runtime does not see the HTTP
method, so it tells stored-response routes by path shape and refuses any body on them (400 `invalid_body`). What is
governed, the refusal codes and the limits are in [responses-api.md](responses-api.md).

## `acting_as`: on behalf of a person

A multi-user application attributes each call to the person it is for. The person's own workspace token travels as
`X-CC-User-Token` next to the application's credential; the control plane resolves both and returns a bundle for the
delegation chain `[person, application]`. The application's principal must be a member of the person's workspace
(`workspace_not_permitted` otherwise). Every tool, asset and budget decision requires both links. **Project decisions use
the chain's origin, the person**, as the proxy does: the application's service principal can act in the person's
personal project when it acts for that person, and nothing else about the person is reachable without the person's token.
The runtime never trusts a user id the application supplies; it holds only what a token proved to the control plane.
It keeps each person's bundle under a keyed hash of the whole token (secret part included), so a token that merely
shares a held token's public id never reaches that person's bundle. Principal ids are user names, so an email or UPN
(`ann@example.com`) works as the person or as the application's principal.

## Runs, conversations, tool checks and governed transports

The framework middleware is built on a few primitives of the runtime that you can also use directly. They add no decision
logic: verdicts come from the same Rust core.

- **`acting_as(run=, conversation=)`.** Besides `user_token` and `project`, a scope can name a run (Node
  `actingAs({ run })`): every call inside it is one run, so the guard's turn counting and runaway checks span the calls
  (without it every embedded call is its own run). `run` is an id of 1 to 128 characters of `[A-Za-z0-9_.:-]`.
  `conversation` (1 to 64 of the same) is sent as `X-CC-Conversation`; an application header with a different value is
  refused `invalid_conversation`, the core's rule. A bad value is a `ValueError` (Node `TypeError`) before any call. The
  inner scope wins field by field. `rt.conversation_id(framework, thread)` (Node `await rt.conversationId(framework,
  thread)`) answers the keyed digest (`fw` + 30 hex) of a framework's thread id, so thread ids (often emails or user ids)
  stay out of records; the key is the install's vault key when configured, else random per runtime.
- **`tool_call`.** `rt.tool_call(name, server=None, require_acting=False)` (Node `await rt.toolCall(name, { server,
  requireActing })`) answers a `ToolVerdict` (`allowed`, `code`, `outcome`, `request_id`): may the tool run now, from the
  bundle held now (grants, the person-and-application chain, asset rules, the unregistered-tool policy), with one
  content-free `tool_decision` record (`direction: execute`) queued under the current run. `server` makes the key
  `mcp__<server>__<name>`. It takes no arguments: what a tool is given is never seen. On the warm path it needs no
  network and no lease; `tool_call_async` runs a cold fetch in a worker thread. It **raises** `Refused` / `RefusedError`
  (`policy_unavailable`, `invalid_bundle`, `embedded_not_permitted`, ...) when no verdict can be had: a tool whose
  verdict cannot be computed must not run, so there is no default answer.
- **`require_acting`.** `rt.wrap(client, require_acting=True)` (Node `{ requireActing: true }`), `governed_http` and
  `tool_call` accept it: a call with no `acting_as` user token in scope is refused `acting_required` (403) before any
  bundle is fetched, and on a client the requirement stays for good. Use it whenever a client serves people, so a lost
  person cannot fall back to the application's own principal, whose rights can be wider than the person's.
- **`governed_http` / `fetch`.** For libraries that take an HTTP client or a `fetch`:
  `rt.governed_http("anthropic" | "openai", aio=False, **httpx_kwargs)` answers a governed `httpx.Client` (`AsyncClient`
  with `aio`), and Node `rt.fetch(family)` a governed `fetch`. A refusal comes back as the refusal response the proxy
  would send (client-shaped body, `x-should-retry: false`), not as an exception; Node's refusal status is one no client
  retries (408, 429 and 5xx become 403, the real one in `x-cc-refused-status`), and `rt.wrap(client, { nonRetryable:
  true })` gives a wrapped client the same behaviour for callers that retry on status.

## What the application sees when something fails

Nothing is ever sent to the provider ungoverned in shared mode. A call that cannot be governed raises `Refused` (Python)
or `RefusedError` (Node) **before any provider request**. For a wrapped client it is the provider SDK's own status error
class as well (`anthropic.PermissionDeniedError`, `openai.BadRequestError`, ...), carrying the body the proxy would
have sent, shaped for the client's family, and is not retried.

| Situation | Result |
|---|---|
| Workspace is `proxy_only` | `embedded_not_permitted` (403), nothing fetched or sent |
| No bundle yet and the control plane unreachable | `policy_unavailable` (503) |
| Bundle expired (lifetime 30 to 300 s) and the control plane unreachable | `policy_unavailable` |
| Control plane unreachable, bundle still valid | calls pass on the held bundle |
| Token revoked, member removed, placement turned off | refetch refused: the bundle is dropped at once, calls refused |
| Budgeted workspace, no valid lease | `budget_unavailable`, even if the org's cost rules fail open |
| Budget exhausted (blocking) | `budget_exhausted`, as the proxy |
| Usage queue full (50,000 unsent rows) | `records_backpressure` |
| Base URL is one of the install's proxy URLs | `embedded_behind_proxy` at `wrap` and per call (already governed) |
| Request body is not a JSON object | `invalid_body` (400): embedded-only, the proxy forwards it unchanged |
| Bundle bad, or a contract the core does not know | `invalid_bundle` |
| Bundle over 512 KiB | `bundle_too_large` (413) |
| Dashboard in local mode | `runtime_shared_only` (`RuntimeError` / `Error` at open) |

The proxy's own refusal codes and bodies are the same strings built by the same Rust: `tool_not_permitted`,
`invalid_tools`, `tool_filtering_unsupported_path`, `budget_exhausted`, `project_not_permitted`, `project_archived`,
`invalid_conversation`, guard and moderation blocks, and the secret guard's block. `unsupported_path` is the refusal of a
path the core does not govern.

Authentication endpoints are the one exception: a client-credential token fetch to a provider's own token endpoint
(Anthropic's `POST https://*.anthropic.com/.../v1/oauth/token`, OpenAI's `POST https://auth.openai.com/oauth/token`,
https only, the provider's own hosts only, no query) passes through ungoverned
in both languages, because it is not a model call. Every other non-model path still refuses.

**How fast a change reaches a running application.** A background poll of `GET /api/runtime/epoch` runs every 15
seconds (jittered down by up to 20%, never longer). A moved epoch or policy version refetches every held bundle.
Credential, placement, guard rule and setting, budget and proxy-URL changes bump the epoch in their transaction;
catalog changes move the policy version; `cc.config.json` rules and the proxy settings read from the environment are
compared by digest. The stated bound for a revocation is therefore **about 15 seconds plus one fetch while the control
plane is reachable, and at most the bundle lifetime while it is not**. A bundle's expiry runs on the monotonic clock
from the fetch, so changing the wall clock cannot extend it, and a bundle older than the last epoch the host has seen is
refused.

## Budgets and leases

A workspace with a budget cannot be enforced by a purely local limit, and a per-call reservation would put the control
plane on the call path. Instead the host holds a **lease**: a signed slice of the remaining budget.

- **Size.** `min(10% of what remains, the workspace's largest lease, what remains)`; the largest lease defaults to $2
  and is set per workspace. A lease lives 60 seconds and is refreshed at half its life or half used. A host holds
  **one lease per held bundle** (the runtime's own, and one per person under `acting_as`); concurrent first calls share
  one grant. A blocking budget whose ledger has reached its limit grants nothing and the host refuses
  `budget_exhausted` until the period ends or the limit is raised. When only other hosts' leases hold what remains,
  the grant is a transient zero lease (`budget_unavailable`, never sticky): the host asks again once those leases
  settle or expire. A grant answered 429 or 503 is not asked again before its `Retry-After`.
- **Counted as spent.** Every active lease counts in full as spent for every proxy replica and every other grant, so
  holders cannot double-spend the same slice. When the lease is settled (replaced, expired, dropped, or the runtime
  closes) its unspent part is released. A lease is settled only when no call admitted on it is still open and the
  usage naming it has been accepted; a settlement that meets an outage is retried. A newer bundle takes over the
  lease it replaces, with what was already spent on it.
- **A refused upload.** A batch the control plane refuses outright (a person's revoked token, say) is dropped and
  counted (`batches_dropped`), never retried, and never holds up the other batches; the leases its usage names are
  left to expire and are charged in full. An outage (no answer, 5xx, 429) keeps the batch and retries it.
- **Close.** `close()` waits for calls still open and uploads in flight, uploads what is queued (retrying a failed
  upload) and settles what it may, all within 5 seconds of real time, plus the transport timeout (5 s to connect,
  10 s to read) of a request already sent when that time is up. What is left then is charged in full at its expiry.
- **Charging.** The host debits its lease locally for the verdict only and uploads token counts. **The server prices
  them** and charges the budget ledger once per request id; a cost figure from a host is never accepted.
- **A lease that is never settled** (a crashed process) is **charged in full** when it expires. A settlement or a
  correction that arrives within **24 hours** corrects it down to the priced usage; later, the full charge stands and the
  late settlement is refused `lease_settlement_late`.
- **Overshoot bound.** A workspace can pass its limit by no more than the leases outstanding plus the calls in flight on
  those hosts. Per-process guard counters are per process, as they are per proxy replica; there are no per-workspace
  quotas across embedded processes.
- **Fail mode.** A budgeted workspace with no valid lease is `budget_unavailable` (embedded is closed whatever the
  org's `cost_rules_fail` says). A workspace without a budget needs no lease.
- **A proxy replica keeps the peak.** A proxy's budget book never goes below the largest spend it has seen in the period.
  A lease's reservation that is later released or corrected therefore stays counted by a proxy replica that saw it until
  the period ends: over-counting, never under-counting.
- **A renewed host id.** If the control plane answers `host_conflict` (another process used the id), the host takes a new
  id; the lease granted to the old id cannot be settled by the new one, so one lease is charged in full at its expiry.

## What is uploaded

Content-free records by default, batched every 2 seconds or 200 records, gzip, at most 1 MiB, with an idempotency key kept
across retries: run begin (with the run's client label: the wrapping adapter's id or the `client=` runtime
argument) and end, usage (model and token counts, the lease id), the decision summary, trace steps
(component, action, durations, token counts), tool decisions (tool key, outcome, reason), guard, budget and moderation
events, and per-minute outcome counts. **By default never** prompts, replies, tool inputs or outputs; **never**, in any
setting, vault originals, headers, tokens, keys or cost figures. The server binds every record to the credential that uploaded it and refuses a record
that names another workspace or principal, or whose strings have the shape of content. Two bounded queues hold records
in the process: telemetry (10,000, oldest dropped and counted) and usage (50,000 usage rows, never dropped; a run's `run_begin` row waits in it too but does not count toward the
limit; `agent` and `prompt_score` rows wait in the telemetry queue and do count, so `records_backpressure` starts at 50,000 waiting usage, agent and prompt_score rows). The field list is in
[telemetry-datasheet.md](telemetry-datasheet.md#embedded-sdk-upload-to-your-own-control-plane-outside-this-catalog) and
the tables they land in are in [data-map.md](data-map.md). Content is the one opt-in exception, below.

### Opt-in content capture

Off by default at every layer. The text of the newest message of a call and of its whole reply (a streamed reply is not
captured) is uploaded only when the **control plane's own settings** say so, under the same rules as the proxy's content
storage: install floor (`CC_PROXY_STORE_CONTENT`) > organization > workspace > client profile (the application's, else
the built-in `embedded_sdk` profile), strictest wins, and the content privacy mode (Standard, Encrypted, Sealed). The
decision is made twice by Rust, never trusted from the host:

- the signed bundle carries `content: {store, mode}` (absent means off), and the runtime emits `content` records only
  when it is on and the mode is not Sealed, from the secret guard's output: PII replaced one way, and a text with a
  secret in it is never captured, redacted or not;
- at upload the ingest check takes the same two facts from the server's settings **at that moment** (a setting turned
  off stops uploads at once, whatever bundle the host holds), refuses a `content` record `content_not_permitted` unless
  on and not Sealed, refuses `content_unredacted` if the secret guard finds a secret, replaces PII again and bounds the
  text at 32 KiB.

The server stores it with the workspace's privacy mode (`privacy_mode` / `content_protect`): redacted in Standard,
ciphertext in Encrypted, nothing in Sealed; always `redacted`, never vault-tokenized, never restorable (the host has no
vault key). Rows are `cc_content` (`source_type` `emb_prompt`, `emb_reply`, `emb_tool`) linked by `cc_embedded_content`.
The run page's Trace tab says per request: text stored, stored encrypted, hidden from your role, not stored by policy,
Sealed, or not uploaded; text is shown only to a principal with the `content` permission. Design and tests:
the spec.

### Run tree and the `agent` record

The runtime sees each wrapped call's request (and, for Anthropic Messages, its reply, whole or streamed). A Task / Agent
tool call queues a pending sub-agent spawn keyed by a hash of its prompt; a later call whose first user message is that
prompt is the sub-agent's, and its `run_begin` carries `parent_run_id` (and the client), so the control plane's runs table
holds the same tree the proxy builds and the delegation and plan APIs return it with no code change. A host that names
the sub-agent's run keeps its id; otherwise the child id is derived from the parent and the tool call id. The tree is
kept in the host's book (the same one that keeps turn counts), so it survives a bundle refresh; it is lost when the host
process ends. Anthropic Messages, OpenAI chat and Responses requests are read; Bedrock and Gemini calls are not.

One new record kind, `agent`, carries what the runtime tallied for a run, content-free: `run_id`, `parent_run_id`,
`subagent_type` (a plain label, dropped when it is not one), `plan` (`pending`, `in_progress`, `completed`, `other`: four
counts and no other key, so a todo title cannot ride in it), `replans`, `spawns`, `depth`, `tool_errors`, `retries`,
`turns` (counts) and `planned` (a bool). It is sent when the tally changed, at the end of a call. The server stores the
parent link, the sub-agent type, `turns`, failed tool results and one counts-only plan snapshot per plan change; the
other counts are derived from the tree and the snapshots when read. Plan item titles, plan text and tool inputs are never
uploaded (decision 20: the upload rule above is unchanged). Plan metrics start at the embedded release that carries this
record; older runs read "plan not recorded".

Bounds. The control plane keeps at most 200 plan snapshots per run (a changed tally past that is refused `plan_snapshot_cap`,
counted like any refusal) and at most 200 status codes per snapshot; an empty plan or one over 1,000 items is refused
`invalid_plan`. The runtime's book keeps at most 4,096 runs and 1,024 pending spawns: past a cap the oldest run is forgotten
(its tallies and the conversations that pointed at it) and a full spawn queue is cleared, so a very long-lived host can lose a
link but never grows without bound.

### Prompt scores

For each new human prompt of a run the runtime scores the text with the rule-based scorers (`cc_observe::prompt_scoring`:
cost and cache, compressibility) and uploads one `prompt_score` record per dimension: `run_id`, `turn_seq`, a dimension
label and a whole number 0..100. The prompt is scored in memory and dropped; no text, finding or hash of it is uploaded
(there is no field that could hold one, and the server's check refuses any other key). The server identifies the prompt
by a hash of the run and the turn, stores it as the run's `user` prompt with its scores, and a run that has a scored
prompt stops reading `no_prompt` as the reason its origin is unknown. The prompt-effectiveness endpoint then shows the
embedded run under its client. **There is no clarity score from an embedded host:** clarity is judged by an LLM, which the
runtime does not call, so the check refuses a `clarity` record and an embedded client's score relation reads "not enough scored
prompts". The scores are stored with judge `rules`. A run that was `unknown` only for want of a prompt takes its origin from its
client when its first prompt is scored (`human` for Claude Code, `script` for any other client) and loses the `no_prompt` reason:
the origin of an embedded run can flip from `unknown` once, on its first scored prompt.

The policy bundle a host fetches holds only its principal's facts: the chain's own tool verdicts keyed by **salted
digests** (no tool name appears), the projects of its workspace the chain's origin may enter, the effective Guard rules,
the moderation, vault and provider settings, the workspace's display name and budget facts, and the install's proxy
URLs. Never other workspaces' names, ids, rules or grants, secrets or references. The runtime keeps bundles in memory
(LRU, 1,000), and optionally on disk (`runtime.disk_cache: true` in `cc.config.json`, off by default): signed bundles in
`~/.context-compiler/runtime/`, directory `0700` and files `0600`, re-verified on every load, never holding a token.
On Windows the directory and files get a user-only ACL (inheritance removed); a directory whose permissions cannot be
restricted is not used. Only the application's own principal's bundles are cached, not `acting_as` ones.

## What a tampered application can do

The embedding application is inside the trust boundary **of its own principal only**.

It **can**: call the provider without the SDK (it holds the provider key), patch or monkeypatch the SDK, change its local
verdicts, under-report its own usage, drop its own telemetry.

It **cannot**: obtain the policy, names or ids of other principals or workspaces; act as another principal (that needs the
principal's token); write records, runs or spend into another workspace; unblock or raise a budget (the ledger and the
limits are server-side; skipping a lease only means its spend is unrecorded); use server-side resources (the MCP
gateway, assets) beyond its grants; keep a revoked token working beyond the bound above; extend a bundle or a lease (a
signature and a monotonic expiry).

Under-reporting can be detected by comparing against the provider's or a gateway's own usage (the reconciliation of
[gateways.md](gateways.md)), which shows spend AQ never saw.

**For enforcement against the application's owner, use the proxy and do not give the application a provider key.** That
is why placement is an org admin's decision per workspace and is off by default. There is no way for the control plane to
attest that a host runs an unmodified SDK.

## Limits

- **Embedded behaves like the proxy, with these differences.**
  - Compression: Python only, Anthropic only; Node none.
  - Not done in the process: prompt scoring, ask-first, tool-decision observation, the guard's tool-call loop checks and
    the subagent slot queue. A resent conversation history is moderated as if all of it were new, so a `warn` can repeat
    (the proxy's `seen_history` counts only new text).
  - A text over 16 MiB counts as a secret (embedded only; the proxy lets it through unscanned).
  - Secret and PII cap: a workspace's `on_secrets` of `pass` compiles to `warn`, `redact` compiles to `block`; PII
    redaction is never applied while the vault is on (`redact_pii` off with the vault), as in the proxy. The bundle states
    the proxy's effective policy, never a looser one.
  - The gateway metadata header (`cc_request_id`) is **not** added when the application's base URL is a registered
    outbound gateway, so reconciliation cannot match those calls (carried to the engine work, R4).
  - OpenAI chat streams: the runtime asks the provider for usage (`stream_options.include_usage`) and removes the
    usage-only chunk unless the client asked for it, exactly as the proxy does (the proxy does so in local mode too; a
    verified inbound gateway's client gets the chunk).
- **Both placements share these gaps, carried to the wider-context-types work.** Secret and PII scanning does not read
  list-form system prompts, list-form `tool_result` content, OpenAI requests or whole OpenAI replies; secrets in an OpenAI
  stream are recorded but still reach the client. Moderation, guards, the PII vault and compression act on Anthropic
  requests only. The proxy keeps no run for an OpenAI chat call, so on the cost page those calls are on the unattributed
  row; an embedded OpenAI call is a run attributed to its workspace.
- **Salted digests leak a little.** A bundle's tool digests reveal, install-wide, how many tools are registered and, to
  someone who guesses a name, whether that name is registered anywhere. They never reveal names, asset ids or
  namespaces.
- **Very large registries.** A bundle over 512 KiB (about 7,000 registered names) is refused `bundle_too_large`
  (fail closed). Such an org cannot use embedded until bundles are scoped further.
- **Keys.** A running host keeps trusting a signing key that was removed until it refetches keys, which it does when a
  bundle names an unknown key; a host with pinned keys needs its pins updated.
- **Disk cache** is off by default and, on Windows, costs four `icacls` runs per write.
- **Process model.** A forked child (gunicorn `--preload`) gets no lease, queue, thread or host id from its parent. A
  Node process has one runtime; worker threads open their own.
- **Not here yet.** Moving the proxy onto the same Rust sequencer (the `cc-engine` stage, R4) so parity is held by the
  goldens and the corpus until then; compression in Node; uploading content from embedded hosts; MCP and A2A calls governed in the process (the SDK uses the MCP
  gateway over HTTP); other providers' SDKs; push invalidation over a held connection. Framework middleware is built (LangChain and LangGraph, OpenAI Agents SDK,
  Claude Agent SDK, Vercel AI SDK, Strands, CrewAI: [framework-middleware.md](framework-middleware.md)); the OpenAI Responses API
  and other providers (Bedrock, Vertex, Gemini, Ollama, LiteLLM) are not covered by it.

Control-plane routes and their rate limits (per minute): `GET /api/runtime/policy` 60 and `GET /api/runtime/epoch` 20
per credential **and host** (the SDK's `X-CC-Host`, else the client address), under a per-credential ceiling of 6,000
and 2,000, so up to 100 worker processes sharing one credential each keep their full rate (an epoch poll every 15 s
is 4 a minute, so about 500 processes poll within the ceiling); `POST /api/runtime/lease` 600 and
`POST /api/runtime/records` 600 per credential; `GET /api/runtime/keys` needs no credential and is limited to 60 per
minute per address. A caller over a limit gets 429 with `Retry-After` and the SDK backs off. Tested end to end by demo 7 (`demo/c3/embedded_sdk.py`).
