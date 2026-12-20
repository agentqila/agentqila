# A2A gateway (shared mode)

The proxy can stand between an agent and a **remote A2A agent**. The calling agent talks A2A to an AgentQila URL.
The gateway decides whether every link of the caller's delegation chain may use that agent. It keeps the remote
agent's credential, scans what passes in both directions, carries the chain from hop to hop itself, and quarantines the
agent when its Agent Card changes. Teams never hold the upstream credential, and a caller can never claim to act for
someone it does not act for.

The gateway is part of the proxy (`proxy/cc_proxy.py`). It answers at `/a2a/<workspace id>/<agent name>`, its card at
`/a2a/<workspace id>/<agent name>/.well-known/agent-card.json`, and push webhooks at `/a2a-push/<config id>`. It runs
in **shared mode only**: in local mode every `/a2a` and `/a2a-push` request is `404 a2a_gateway_shared_only`, and LLM
traffic is unchanged. Every decision is made in Rust:

- access and chain rules: `cc-catalog` contract 7, `agent_decide` / `chain_decide`;
- protocol, ids, content, card and push URL rules: the new crate `cc-a2a`;
- tickets, the delegation assertion and card signatures: `cc-identity` contract 5.

Python carries the HTTP, the SSE relay, the database, DNS and the records. The design and decisions AG1–AG34 are in the
plan 2026-10-23-c3-r4-a2a-gateway.md.

Contents: [What it does](#what-it-does) · [Protocol version](#protocol-version) ·
[Register an agent (org admin)](#register-an-agent-org-admin) · [Connect a client](#connect-a-client) ·
[What a caller sees](#what-a-caller-sees) · [Content in both directions](#content-in-both-directions) ·
[Quarantine and approval](#quarantine-and-approval) · [Delegation and tickets](#delegation-and-tickets) ·
[Push notifications](#push-notifications) · [Records](#records) · [Settings](#settings) ·
[Several replicas](#several-replicas) · [Limits](#limits) ·
[Sharing between installs (next)](#sharing-between-installs-next) · [Checks](#checks)

## What it does

| Question | Answer |
|---|---|
| Who may call an agent? | Every link of the caller's chain (the person, then each agent acting for them) must hold `read` on the agent's asset in a workspace bound to its catalog. This is the same privilege that opens a tool ([security.md, "Asset grants"](security.md#asset-grants-shared-mode)). A refusal is answered before anything reaches the remote agent. |
| Who holds the agent's credential? | The proxy, as a reference to a secret. It is added to upstream requests only. No caller header, AQ token or ticket is ever forwarded. |
| What if the agent quietly changes its card (a skill, the endpoint, the auth scheme)? | The agent is quarantined on every replica until an approver accepts the new card digest. |
| Can a chain of agents loop, recurse without bound or launder a privilege? | No. The chain is the intersection of every link. Depth is capped per agent (default 3 agent hops, never more than 8 links), and an agent already in the chain is refused. |
| Can a caller forge whom it acts for? | No. The chain comes only from AQ credentials and CC-issued tickets. Identity headers and AQ metadata a caller sends are stripped. |
| Does content leak? | Caller messages and agent answers pass the secret guard and moderation. A sealed handoff package is verified and imported by the existing governor at the gateway. Nothing the gateway sees is stored. |
| What is recorded? | Ids-only task rows and content-free decision rows. Never message parts, artifacts, URLs, tickets or tokens. |

## Protocol version

**A2A 1.0.0**, as read from <https://a2a-protocol.org/latest/specification/> on 2026-10-23. Wire version `1.0` is sent
as the `A2A-Version` header. The gateway uses the **JSON-RPC 2.0 binding over HTTP(S), with SSE streaming**, both towards
callers and towards the upstream agent.

- Method names are 1.0's PascalCase names (`SendMessage`, `GetTask`, ...).
- A request without `A2A-Version`, or with any value other than exactly `1.0`, is refused with JSON-RPC `-32009`
  (`VersionNotSupported`). By the spec, an empty value means 0.3.
- 0.3 method names (`message/send`, `tasks/get`, ...) are refused.
- An upstream whose card offers no `JSONRPC` interface at `protocolVersion` `1.0` is refused at probe time
  (`agent_unavailable`).
- The gRPC and HTTP+JSON bindings and a 0.3 translation layer are out of scope (added on demand).

## Register an agent (org admin)

1. **Register the agent as an asset** of kind `agent` in the catalog. The asset's name is the path segment
   (`[A-Za-z0-9_.-]{1,64}`). Its schema decides who can be granted `read` on it.
2. **Add a gateway row** in Account › Agents › A2A gateway (or `POST /api/account/a2a-agents`, org admins only):
   - `card_url`: `https://` only, no user info, query or fragment, and the path ends in
     `/.well-known/agent-card.json`. If `CC_A2A_ALLOWED_HOSTS` is set (comma-separated suffixes that start with a dot),
     the host must end with one of them. The endpoint the gateway calls is taken from the approved card's first
     `JSONRPC` 1.0 interface, and it is checked by the same rule on every request.
   - `credential_ref` (optional): `env:CC_A2A_SECRET_<NAME>` or `file:<path inside CC_A2A_SECRETS_DIR>`. Anything
     else, including a secret value, is refused (400). The value is read when used and is never stored, returned or
     logged. A set reference that cannot be read gives `503 upstream_credential_unavailable`.
   - `credential_header` (optional): the header the secret is sent in (default `Authorization: Bearer <secret>`).
   - `probe_ttl_s` (15 to 3600, default 60): how long a replica trusts its last look at the card.
   - `max_depth` (1 to 7, default 3): the most agent links a chain may hold, this agent included.
   - `delegation` (default off): issue delegation tickets to this agent (see below). This needs the agent enabled as a
     caller.
   - `forward_identity` (`none` by default, or `cc_jwt`) and `subject` (`pairwise` by default, or `principal_id`): see
     [Identity sent upstream](#identity-sent-upstream).
   - `task_limits`: `max_messages` (default 50), `max_bytes` (default 32 MiB), `max_wall_s` (default 900) and an
     optional `spend_usd`: the task's LLM budget. Calls made under the task's delegation tickets are children of the
     task run, and the Guard blocks them (`task_spend_usd`, HTTP 400) once the task run's spend reaches it, on every
     replica and whatever the Guard's own limits are.
   - `caller_rpm` (default 60) and `caller_open_tasks` (default 8): the limits per caller.
   - `allow_binary_parts` (default off).
   - `upstream_auth`: only `secret_ref` is accepted. `obo` and `peer_install` are reserved and refused
     `not_available`.
3. The create answer says whether the first probe **observed** the card. An agent whose probe failed stays `pending`.
   Press Probe, or wait for the first request, to probe it again.
4. **Review and approve.** The agent stays `pending` until an approver opens Review and approves **that digest**. Review
   shows skills added, removed and changed by id, and changes to interfaces, security schemes, capabilities, extensions
   and the provider, next to the full card. Until then every method answers `agent_pending`.
5. **Grant `read`** on the agent's asset to the people, groups, service principals and agents that may call it.

Editing the card URL, the credential or `upstream_auth` resets the agent to `pending` and withdraws it everywhere.
Disabling or deleting it withdraws it as well. Narrowing a setting (delegation off, a lower `max_depth`, binary parts
off) also withdraws. Each write waits for the replicas' acknowledgement (`replicas: {acked, pending}`).

### Who may approve

An approver is an org admin, or a caller who holds `manage` on the agent's asset in the workspace named by
`X-CC-Workspace`. As with the MCP gateway, the role ceiling means **approval is org-admin only today**. Someone who may
only browse the asset gets `403 manage_required`. Anyone who is not an org admin sees the card with every string that
names the card's or an interface's host replaced by `HIDDEN`; `diff.endpoint_changed` still tells them the endpoint
moved.

### An agent as a caller

An agent that calls other agents, or calls the LLM proxy or the MCP gateway itself, needs its own identity. **Enable
caller** (`POST /api/account/a2a-agents/<id>/caller`) creates an `agent` principal whose id is the asset id. Its
memberships are limited to workspaces that bind the asset's catalog. The call issues OAuth client credentials; the
client id and secret are shown once. The agent gets `sp_access` tokens from `/oauth/token` (client credentials grant),
exactly like a service principal. Give that principal its own grants on other assets. **Stop caller** disables the
principal and revokes its credentials and tokens. Each enable issues a new credential and keeps the old ones, so to
rotate a credential, stop the caller and then enable it again.

### Not supported

- **Agents on an internal network.** Card URLs and endpoints whose address is private, shared (100.64.0.0/10), unique
  local, link-local, metadata, multicast or reserved are refused. So are IPv6 forms that embed an IPv4 address. Every
  resolved address is checked again at connect, and the connection goes to the checked address. Redirects are never
  followed. `CC_A2A_ALLOW_LOOPBACK_HTTP=1` allows loopback over `http` or `https`, for tests and the demo only.
- **Per-skill grants.** A2A has no reliable skill selector on a message, so a grant is on the agent as a whole.
- **Per-user upstream identity through OBO.** One credential per agent. The end user is known upstream only through
  AQ's signed assertion (below). OBO token exchange is its own R4 identity track (AG32).
- **Anonymous card discovery.** There is no public card.

## Connect a client

The URL is `<proxy public URL>/a2a/<workspace id>/<agent name>`. The workspace's Agents page shows it, says whether you
may call the agent and why not, and gives copyable snippets. The client sends a AQ credential as a bearer:

- a workspace token (`ccwt_…`), or
- a service principal's or an agent principal's access token (`sp_access`).

The token's workspace must be the workspace in the URL (`403 workspace_mismatch`). A service or agent credential
acts only as itself: the proxy refuses `X-CC-User-Token` on it (only gateway keys may act for a person). A chain whose
origin is a person reaches an agent only through a delegation ticket (see [Delegation and tickets](#delegation-and-tickets)): the
person's call to the first agent issues the ticket, and each later hop carries it.

```bash
export CC_TOKEN=ccwt_...        # a workspace token for this workspace
# the republished card (needs browse on the agent's asset)
curl -s -H "Authorization: Bearer ${CC_TOKEN}" -H "A2A-Version: 1.0" \
  "https://cc.example.com/a2a/<workspace id>/support_agent/.well-known/agent-card.json"
# a message
curl -s -H "Authorization: Bearer ${CC_TOKEN}" -H "A2A-Version: 1.0" -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":"1","method":"SendMessage","params":{"message":{"role":"ROLE_USER","messageId":"m1","parts":[{"text":"Hello"}]}}}' \
  "https://cc.example.com/a2a/<workspace id>/support_agent"
```

Any A2A 1.0 JSON-RPC client that can send these two headers works. Point it at the republished card. Its interface
URL is the gateway, and its single security scheme is "AgentQila credential" (HTTP bearer).

**The republished card.** The gateway answers with the approved card, rewritten by Rust:

- one `JSONRPC` 1.0 interface at `CC_A2A_PUBLIC_URL/a2a/<ws>/<agent>`;
- one bearer scheme;
- `pushNotifications` true only when the upstream offers it and the relay is on;
- AQ's delegation extension added when delegation is on;
- signed with the install's key (A2A §8.4, EdDSA, `kid` of `CC_A2A_SIGNING_KEY`).

Name, description, provider, version and skills stay as approved. Two things are dropped: per-skill
`securityRequirements`, which name upstream schemes, and `iconUrl` / `documentationUrl`, which are outside the digest.
Without a usable signing key the card endpoint answers `503 a2a_not_configured`; an unsigned card is never served.
Without `CC_A2A_PUBLIC_URL` the interface URL is the request's own host, which works for a single host only.

**Linking to the caller's run.** Send `X-CC-Run: <run id>` to make the task a child run of the caller's run. In shared
mode, the proxy returns the run id of each LLM call as `x-cc-run-id`, so an agent can pass it on. The header is handled
like this:

- a run of another workspace is `403 run_not_in_workspace`;
- a run not (yet) known leaves the task unlinked, counted `run_link_unknown`;
- a malformed one is `400 invalid_run`;
- under a ticket, the parent is always the ticket's task run.

Browsers: a request with an `Origin` header is refused (`403 origin_not_allowed`) unless the origin is listed in
`CC_A2A_ALLOWED_ORIGINS` (exact match, comma-separated, default empty). Agents send none.

## What a caller sees

| Method | Answer |
|---|---|
| `SendMessage`, `SendStreamingMessage` | Forwarded after the access, chain, budget, rate, id and content checks. The answer or each SSE event is filtered (below) and relayed with gateway ids. |
| `GetTask`, `CancelTask`, `SubscribeToTask` | Forwarded only for the caller's own task. `SubscribeToTask` on a terminal task answers `-32004`. |
| `ListTasks` | Answered by the gateway from the caller's task rows: ids, last observed state and times. No history and no artifacts. |
| `GetExtendedAgentCard` | The republished extended card from the approved snapshot. `-32004` when the card has none. |
| `Create/Get/List/DeleteTaskPushNotificationConfig` | See [Push notifications](#push-notifications). `-32003` while push is off. |
| a task or context id that is unknown, of another caller or of another agent | `-32001 TaskNotFound` (contexts `-32602`), the same answer as for a missing one. `referenceTaskIds` must all be the caller's. |
| any other method, a JSON-RPC batch, duplicate JSON keys, a 0.3 name | `-32601` / `-32600` / `-32009`; nothing is sent upstream. |

**Ids are the gateway's.** Task ids (`a2at_…`) and context ids (`a2ac_…`) are minted by the gateway. Each is bound to
(workspace, origin principal, chain digest, agent), and the mapping is stored before the answer is relayed. Upstream
ids never reach callers. The upstream cannot keep its callers' tasks apart, because it sees one AQ credential for all
of them, so the gateway does.

**Policy refusals** are HTTP 200 with JSON-RPC `-32000` and
`error.data = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "<code>", "domain": "contextcompiler.dev"}]`.
The message is a fixed string that never echoes input. Reasons:

- access and chain: `no_grant`, `not_bound`, `unknown_scope`, `agent_pending`, `agent_quarantined`, `agent_disabled`,
  `agent_unavailable`, `depth_exceeded`, `delegation_cycle`, `invalid_chain`;
- tasks: `task_budget_exhausted`, `task_closed`, `too_many_open_tasks`;
- content: `secret_blocked`, `guardrail_blocked`, `unscanned_part`, `file_url_not_permitted`, `handoff_blocked`,
  `redaction_failed`;
- delegation: `delegation_unavailable`.

Access is decided before status, so a caller without a grant never learns an agent's status.

**HTTP-level refusals** carry `{"error": "<code>"}`:

| Status | Codes |
|---|---|
| 400 | `parse_error`, `invalid_run` |
| 401 | `credential_required`, `invalid_credential`, `ticket_audience_mismatch` and the other `ticket_*` codes |
| 403 | `workspace_mismatch`, `origin_not_allowed`, `principal_required`, `invalid_chain`, `run_not_in_workspace`, `forwarded_identity_not_permitted`, the card's access reason |
| 404 | `unknown_agent`, `unknown_push_config`, `a2a_gateway_shared_only` |
| 405 | `method_not_allowed` |
| 411 | `length_required` |
| 413 | `body_too_large` |
| 429 | `rate_limited` (with `Retry-After`) |
| 502 | `upstream_unavailable` |
| 503 | `a2a_policy_unavailable`, `a2a_store_unavailable`, `gateway_busy`, `ambiguous_agent`, `upstream_credential_unavailable`, `attribution_unavailable`, `agent_quarantined` (card), `a2a_not_configured` (card, JWKS) |

## Content in both directions

**Caller → agent** (each message, at most 256 parts and 4 MiB):

- `text` and `data` parts pass the secret guard: a secret refuses the message `secret_blocked` and nothing is
  forwarded.
  - The default guardrail presets apply too, so prompt-injection phrasing is refused `guardrail_blocked`.
  - A secret in metadata, ids or extensions is always refused, because structure is never rewritten in place.
- `raw` parts with a text-like media type (`text/*`, JSON, XML, YAML, CSV, at most 4 MiB decoded) are scanned the same
  way. Other `raw` parts are refused `unscanned_part` unless the agent sets `allow_binary_parts`.
- `url` parts are refused `file_url_not_permitted`, because the remote agent would fetch something AQ never sees.
- Every metadata key and extension string under `https://contextcompiler.dev/` is removed.
- The proxy sets the secrets action for A2A to `block` for the whole install. An A2A caller is not an LLM client, so
  the provider policy that can relax it for LLM calls does not apply.

**Governed handoff packages.** A `data` part with media type `application/vnd.contextcompiler.governed-package+json`
is a sealed M1 package ([governed-handoff.md](governed-handoff.md)). Before forwarding:

1. The target agent, as a principal, must hold `read` on the package's source namespace.
2. The source namespace's governor imports the package: MAC, expiry, recipients (which must include the target
   agent), policy, redaction and the blocked set.
3. Replay is checked in the shared single-use store (kind `handoff`).

The released items replace the part as redacted text. Any other verdict refuses the whole message `handoff_blocked`,
and nothing is forwarded. The proxy needs the handoff key (`CC_HANDOFF_KEY_PATH`, the same file on every replica);
without it every package is blocked. Packages in an agent's answer pass unchanged: the caller's side imports them.

**Agent → caller** (every `Task`, `Message`, status and artifact event, and history entry):

- ids are mapped back, and AQ metadata is stripped;
- text, data and text-like raw parts go through the reply secret guard (a secret becomes a redaction marker,
  recorded) and through moderation (redact or block per the Guard's moderation categories; `CC_MODERATION=0` leaves
  only the floor);
- `url` parts pass only for hosts on `CC_A2A_FILE_URL_HOSTS` (default none: replaced by a marker);
- binary parts pass only with `allow_binary_parts`.

Chunked artifacts (`append`) are scanned across chunks. Per artifact id the gate holds back enough text (at least
256 bytes, more while a secret-looking value is still open) that a secret split across chunks is caught before any of
it is sent.

## Quarantine and approval

A replica fetches the card with AQ's credential at most once per `probe_ttl_s`, single-flight, and before forwarding
when its look is stale. When the card declares `capabilities.extendedAgentCard`, the replica also fetches the extended
card (`GetExtendedAgentCard`).

**The digest.** The card is put in canonical form (RFC 8785 JCS) with these changes:

- `signatures`, `iconUrl` and `documentationUrl` removed;
- skills sorted by id;
- the extended card added under `"extended"`.

The digest is the SHA-256 of that form, and it is what an approver approves. A change to any skill, description,
example or mode, or to an interface URL, security scheme, capability, extension or the provider, changes it. Key
order, whitespace and signatures do not. A card may hold at most 512 skills and 1 MiB in canonical form; duplicate
skill ids give `invalid_card`. Upstream card signatures are not verified in this release, because the approved digest
is the trust anchor; `signed` is shown to the reviewer.

- A digest that differs from the approved one **quarantines** the agent. The replica refuses at once. The same
  transaction writes `status = quarantined`, bumps the auth epoch and the `a2a` snapshot kind, and notifies every
  replica.
- While an agent is pending, quarantined or disabled, every method is refused and the card endpoint answers
  `503 agent_quarantined`.
- A probe failure (unreachable, timeout of 10 s, a redirect, a refused address, not a card, no JSONRPC 1.0 interface)
  is `agent_unavailable`: refused, not quarantined.
- Open tasks of a quarantined agent are not cancelled upstream. Their next message is refused.
- **Approve** is bound to the reviewed digest. A newer observation gives `409 card_changed`, and the dialog reloads.
- The detection window is the same as the MCP gateway's: a silent change can go unnoticed for up to `probe_ttl_s` on a
  replica that holds a fresh probe.

## Delegation and tickets

AQ carries the chain; a caller never asserts it.

1. When the gateway forwards a message to an agent that is enabled as a caller and has `delegation` on, it issues a
   **ticket** `cca2a_<43 base64url>` (32 random bytes). Only its SHA-256 is stored, in `cc_a2a_tickets`, with the
   task, the workspace, the chain (origin first, this agent last), the depth, the audience (the agent's principal) and
   an expiry equal to the task deadline.
2. The ticket reaches the agent only inside AQ's A2A extension `https://contextcompiler.dev/a2a/ext/delegation/v1`, as
   message `metadata` `{"ticket", "task", "depth"}`. The URI is added to `A2A-Extensions` and declared in the
   republished card.
3. On its own outbound calls to AQ (the A2A gateway, the MCP gateway, the LLM proxy, the runtime policy route), the
   agent sends `X-CC-Delegation: <ticket>` **together with its own agent credential**.
   - The ticket is admitted only when the credential's principal is the audience, the workspace matches, and the
     ticket has not expired or ended.
   - The call's chain is then the ticket's chain.
   - B's LLM and MCP calls are filtered for `[person, A, B]`, so a tool the person lacks is withheld even if B holds it.
   - B's LLM spend is attributed to the task run, and the ticket gives the Guard the task's `spend_usd` as that run's
     cap: at the cap the next call is refused (`task_spend_usd`). No Guard setting is needed.
4. Each hop is decided again at the gateway: `agent_decide` on the ticket's chain plus the new target. Depth, cycle
   and grants therefore hold for every hop: hop 4 with `max_depth` 3 is `depth_exceeded`, and A → B → A is
   `delegation_cycle`.

A ticket **ends** when:

- its task reaches a terminal state;
- a forwarded `CancelTask` is sent (the tickets end before it goes);
- the task's budget stops it;
- a first answer names no task;
- its deadline passes;
- any ticket of its lineage ends (cancelling the user's task cuts off the whole tree below it).

Replicas cache an admitted ticket for at most 5 s and drop it on `cc_auth`. A withdrawal (auth epoch move) does not
kill tickets blindly: the next use re-decides every hop of the chain on the current snapshot (`chain_decide`). It
refuses `ticket_revoked` only when some hop lost access, such as a revoked grant, a quarantined or disabled middle
agent, or a disabled agent principal.

Other refusals:

- a ticket with another agent's credential: `401 ticket_audience_mismatch`;
- a ticket alone: `401 credential_required`;
- a ticket together with a forwarded identity header: `403 forwarded_identity_not_permitted`.

The proxy strips every `X-CC-*` header, and any header carrying `ccwt_` or `cca2a_`, from what it forwards anywhere.
An embedded app serving as an agent may present the ticket on the runtime policy route only, where the bundle it gets
lives at most 5 s and never past the ticket. Every other runtime route answers `403 delegation_not_permitted`.

### Identity sent upstream

With `forward_identity: cc_jwt`, every forwarded request carries `X-CC-Delegation-Assertion`. This is a JWS (EdDSA,
`typ: cc-a2a-delegation+jwt`) with the claims:

- `iss`: `CC_A2A_ISSUER`, else `CC_A2A_PUBLIC_URL`;
- `aud`: the agent id;
- `iat` and `exp` (at most 60 s);
- `jti`;
- `task`: the gateway task id;
- `sub`: the origin;
- `act`: the chain, as nested RFC 8693 claims.

`sub` and `act` hold **pairwise** ids by default: `ccp_` plus a keyed BLAKE3 of (agent, principal) under
`CC_A2A_PAIRWISE_KEY`. They are stable across a signing-key rotation, and no username leaves the install. `subject:
principal_id` sends real principal ids instead. The public key is served at `GET /.well-known/cc-a2a-jwks.json` (no
private part; `503 a2a_not_configured` without a key). If the signing key or the pairwise key is missing, every
forward to a `cc_jwt` agent is refused `delegation_unavailable` before anything is stored or sent.

## Push notifications

Push is **off** unless `CC_A2A_PUBLIC_URL`, `CC_A2A_PUSH_ALLOWED_HOSTS` and a usable vault key (`CC_ENCRYPTION_KEY`,
64 hex) are all set. While it is off:

- the push methods and a push config inside `SendMessage` answer `-32003`;
- the card says `pushNotifications: false`;
- `/a2a-push/...` answers 404.

When push is on:

- **The caller's config** must name an `https` URL with no user info, fragment or IP-literal host, whose host is on
  the allow-list. A `.suffix` entry matches subdomains; a bare entry matches exactly. The config is stored in
  `cc_a2a_push_configs` with the caller's binding and the chain's principal ids. The caller's `authentication`
  credential and notification token are **sealed with the vault key** (AES-256-GCM); the token AQ gives the upstream
  is stored as a SHA-256. At most 256 configs per task. A config is never echoed with its credential, and another
  caller never sees it.
- **The upstream** only ever gets AQ's URL `<CC_A2A_PUBLIC_URL>/a2a-push/<a2ap_… id>` and a CC-minted `ccpush_…`
  token. It never learns the caller's endpoint or token.
- **A webhook** must carry that token (`X-A2A-Notification-Token` or `Authorization: Bearer`), checked in constant
  time. A wrong, missing or unknown token is 401, a body over 1 MiB is 413, and a payload that is not exactly one of
  `task`, `message`, `statusUpdate`, `artifactUpdate` is 400. A valid one is answered 202 and goes through the same
  answer filter as a stream (ids mapped, AQ metadata stripped, reply secret guard, moderation).
- **Every delivery attempt re-decides every hop of the stored chain**, plus the agent's status, on current facts. A hop
  that lost access, or a quarantined or deleted agent, withholds the delivery.
- **Delivery** goes to the caller's URL from a bounded per-replica queue (1,024 jobs, 4 workers):
  - DNS is resolved once, and every address must be public. The rule refuses loopback, RFC 1918, CGNAT, link-local,
    metadata, ULA, multicast, and every IPv4-mapped and NAT64 form.
  - The connection goes to the checked address with SNI and certificate verification for the host. Redirects are never
    followed.
  - Each attempt has a 10 s timeout. 408, 425, 429 and 5xx are retried after 1 s, 4 s and 16 s; other 4xx and every
    3xx are final.
  - The response body is never read. Delivery is at least once (the caller dedups, as the spec says).
- There is no loopback exception for push, even with `CC_A2A_ALLOW_LOOPBACK_HTTP=1`.

## Records

- **Decisions** go to `cc_tool_access_decisions`, keyed `a2a__<agent>`, with two new phases:
  - `a2a_card`: a card withheld from a caller;
  - `a2a_call`: a refused message, and content findings in either direction. Findings are stored as outcome
    `withheld`, with a reason ending in `_redacted` or `_warned` where that applies. The dashboard labels those rows
    "redacted" and "warned".

  Each row holds the reason, the chain's principal ids and the caller's run id. Allowed calls are counted in the
  per-minute counts.
- **Tasks**: one `cc_a2a_tasks` row per task. It holds the gateway task id, agent, workspace, origin principal, chain
  ids and digest, depth, the upstream task id, the context id, the caller's run id, the task run id, the state,
  created / updated / ended times, the deadline, message and byte counts, the limits and the last refusal reason.
  Contexts are `cc_a2a_contexts` (the id mapping only).
- **The task run** is a run like any other: `uuid5(NS_A2A, "<workspace>/<task id>")`, client `a2a`, with the caller's
  run as its parent when it is linked. It appears in the caller's run tree.
- **Handoff decisions** are recorded as today, with the `a2a_task` id.

No record, log line or status field holds message parts, artifacts, card bodies (cards live only in `cc_a2a_cards`),
URLs, tickets, tokens or credentials. Tickets and tokens are stored as SHA-256 only.

`/__cc_status.a2a_gateway` holds:

- whether the gateway is enabled, and a start failure's type;
- agents by status, probe ages, probe and failure counts;
- refusals and findings by reason;
- tickets issued and ended, and assertions made;
- the push relay's queue depth, drops, deliveries, withheld deliveries and `rechecked_out`;
- whether the signing key and the pairwise key are loaded (never their values), whether rate limits are counted,
  whether `CC_A2A_PUBLIC_URL` is set, and whether governed handoffs are ready.

## Settings

| Setting | Where | Meaning |
|---|---|---|
| `CC_A2A_PUBLIC_URL` | proxy | The gateway's public base URL: the republished card's interface, the push relay URL, the default assertion issuer. Required for push. Unset: the request's own host (single host only). |
| `CC_A2A_ALLOWED_HOSTS` | proxy and dashboard | Optional host-suffix list for card URLs and endpoints (each entry starts with a dot). Unset: any public `https` host. |
| `CC_A2A_SECRET_<NAME>` | proxy and dashboard | An upstream credential, named by `env:CC_A2A_SECRET_<NAME>`. |
| `CC_A2A_SECRETS_DIR` | proxy and dashboard | The directory that `file:` references (credentials and the signing key) must stay inside. |
| `CC_A2A_ALLOW_LOOPBACK_HTTP` | proxy and dashboard | `1` allows loopback upstreams; tests and the demo only. |
| `CC_A2A_ALLOWED_ORIGINS` | proxy | Exact `Origin` values that may call (default none). |
| `CC_A2A_FILE_URL_HOSTS` | proxy | Hosts whose `url` parts may reach callers in answers (`.suffix` or an exact host; default none). |
| `CC_A2A_PUSH_ALLOWED_HOSTS` | proxy | Hosts a caller's push URL may name (`.suffix` or an exact host). Unset: push off. |
| `CC_ENCRYPTION_KEY` | proxy | The vault key (64 hex) that seals callers' push credentials. Unset: push off. |
| `CC_A2A_SIGNING_KEY` | proxy | `env:CC_A2A_KEY_<NAME>` or `file:` inside `CC_A2A_SECRETS_DIR`: a standard-base64 32-byte Ed25519 seed. It signs republished cards and delegation assertions, and the JWKS serves its public half. Unset: the card endpoint and JWKS answer `503 a2a_not_configured`, and `cc_jwt` forwards are refused. |
| `CC_A2A_PAIRWISE_KEY` | proxy | Standard base64 of 32 bytes, its own secret: the key of pairwise subject ids. Unset or malformed: `cc_jwt` forwards are refused. |
| `CC_A2A_ISSUER` | proxy | The assertion's `iss` (default `CC_A2A_PUBLIC_URL`). |
| `CC_HANDOFF_KEY_PATH` | proxy | The handoff key file the governed-package import uses (never created by the gateway). Missing: every package is blocked. |

**The dashboard host needs the same `CC_A2A_*` probe settings as the proxy.** The dashboard probes once when a row is
created or Probe is pressed, so it needs `CC_A2A_ALLOW_LOOPBACK_HTTP`, `CC_A2A_ALLOWED_HOSTS`, and the
`CC_A2A_SECRET_*` / `CC_A2A_SECRETS_DIR` values the proxy has. Otherwise the two disagree about which agents can be
reached.

## Several replicas

Agents, cards, tasks, contexts, tickets and push configs are shared rows. Any replica serves `GetTask`, `CancelTask`,
`SubscribeToTask` and webhooks for any task, and no affinity is needed. The bounds are in
[deployment/scale-out.md](deployment/scale-out.md#bounds), and the `a2a` snapshot kind shows in
`/__cc_status.snapshots.kinds.a2a`. Every replica needs the same `CC_A2A_SIGNING_KEY`, `CC_A2A_PAIRWISE_KEY`,
`CC_ENCRYPTION_KEY` and handoff key file. The replicas' key-fingerprint check does not compare the A2A keys yet, so a
mismatch is not reported as `replica_misconfigured`: card signatures and pairwise ids would differ by replica.

## Limits

**Accepted limits of this release:**

1. **Split secrets across push webhooks.** A secret split across two push webhooks (two chunked artifact payloads) is
   caught only within each payload. Each webhook is decided by its own gate, so the carry window does not span
   webhooks. Streams (`SendStreamingMessage`, `SubscribeToTask`) do carry it across chunks.
2. **The push delivery queue is in memory on each replica.** It is bounded (1,024 jobs), drops the oldest job when
   full (counted in `drops`), and is lost on restart. Delivery is at least once only while the replica lives.
3. **The open-task limit is per (workspace, agent, origin).** A person in two workspaces gets `caller_open_tasks` in
   each. The per-caller rate key is (agent, origin).
4. **A refused message still counts toward its task's budget** (messages and bytes), on the caller's own task only.
   Another caller's task id never spends a task's budget.
5. **Re-enabling a disabled agent returns it to `pending`.** Its approval is dropped, so an approver must approve the
   card again. Re-enabling also turns its agent principal back on, with no credentials until the caller is enabled
   again.
6. **The dashboard host needs the same `CC_A2A_*` probe settings as the proxy** (see Settings).
7. **Secrets in push payloads.** With `on_secrets=block`, a push payload holding a secret is dropped whole and recorded
   `push_secret_blocked`. In redact mode it is redacted. The proxy sets `block` for A2A today, so a webhook with a
   secret is never delivered. Answers to direct calls and streams are redacted in either mode.
8. **Push re-decisions.** Every push delivery re-decides every hop of the stored caller chain. The origin is decided at
   the least role (`viewer`), so it never gets more than it had. Push configs stored before this release have no chain
   and are never delivered (`push_chain_unknown`).

**Also:**

- **Sizes and times.**
  - Requests up to 4 MiB (the webhook body up to 1 MiB); upstream responses and SSE events up to 16 MiB; a card up to
    1 MiB.
  - Connect 5 s; first byte 120 s for a blocking `SendMessage`; SSE idle 300 s; a stream at most 3,600 s; a probe 10 s.
  - At most 256 gateway streams per replica (`503 gateway_busy`).
- **Budgets and rate.** Task budget defaults: 50 messages, 32 MiB, 900 s. When it is exhausted, the gateway sends
  `CancelTask` upstream once across replicas (best effort, 5 s), and the next message is `task_closed`. The rate limit
  is shared through the cc-scale window `a2a_rpm`, within the scale-out bound (over-admission ≤ 2 s × rate). Shared
  mode without the counter book refuses (`a2a_policy_unavailable`).
- **Ended rows.** A send answered with a plain message (no task) leaves an ended `COMPLETED` task row, which
  `ListTasks` shows. The row has to exist before the upstream call for the open-task count and the ticket.
- **`ListTasks`** answers ids, states and times only, never history or artifacts.
- **`AUTH_REQUIRED`** passes as a state, but in-task credentials are not relayed: a caller's message on such a task
  still goes through the secret guard. Configure the agent's credential in AQ instead.
- **Ticket re-checks** use the agents' status in the database: a quarantine one replica has seen but not yet written
  is not part of it. Quarantine is written in the same transaction, so this lasts only until that commit.
- **Settings are install-wide.** Moderation and the secrets action are one install-wide setting, not per workspace.
- **Card and number details.** Number values with more than about 16 significant digits may be parsed 1 ULP off. The
  digest stays deterministic for the same text.
- **Performance.** The gate's `decide` plus `server` on a 64 KiB text message is about 1.8 ms p95, bound by scanning.
  The target was relaxed from 150 µs to ≤ 3 ms, and faster scanning is carried to the R4 engine work.
- **Embedded SDK helpers.** `rt.a2a_headers()` and `rt.acting_under(ticket)` (AG34) are not in the SDKs yet. Send
  `X-CC-Run` and `X-CC-Delegation` yourself.
- **One trust domain per install.** As with the MCP gateway, the Account routes are install-wide on a
  multi-organization install.
- **Out of scope for this release:** OBO token exchange and IdP access tokens at the gateways (R4 identity track);
  sharing between installs (next track, below); gRPC, HTTP+JSON and 0.3; verifying upstream card signatures against
  pinned keys (with sharing); per-skill grants; A2A artifacts as compiled context (R5); AG-UI / A2UI (R5); argument-level
  policy beyond the secret guard, moderation and handoff governance (Guard by level).
- **Not yet exercised** against a real remote A2A agent or the official A2A SDKs, only against the fake agent in
  `python/tests/fake_a2a.py`.

## Sharing between installs (next)

Sharing by reference (programme v3 §5) has a call go recipient gateway → provider gateway over A2A. The provider checks
the recipient and the terms, applies its own Guard rules, redaction and budget, and records the recipient's chain as
ids only; revocation refuses the next call. This release builds both ends' machinery. The sharing track adds the share
objects and two adapters, and no new message type, method or record kind:

| Sharing need | Where it lands today | What the sharing track adds |
|---|---|---|
| Recipient side calls a shared agent | An `agent` asset registered at the recipient, whose card URL is the provider gateway's card (AG11). | `upstream_auth = peer_install` (now reserved, refused `not_available`): the recipient install's mTLS or OIDC federation credential instead of a secret reference. The share manifest's key verifies the provider's **signed republished card** (AG16) in place of digest approval. |
| Provider knows who calls | The provider gateway's inbound resolver (AG4). | A `peer_install` resolver: the recipient install's credential becomes a `recipient` principal. The recipient's assertion (AG9, verified with the recipient's JWKS from the share record) supplies the remote chain as **opaque pairwise ids**, recorded and never granted. |
| Provider applies its rules | `agent_decide` (AG6) and the gate (AG23–AG26), unchanged. | Grants on the shared agent to the `recipient` principal; share terms (budget, rate, labels) map onto the task limits and the per-caller limits. |
| Revocation refuses the next call | Withdrawal → auth epoch → resolver and snapshot (the quarantine path). | Revoking a share disables the recipient principal (one epoch bump). |
| Two-sided audit, ids only | The records above, on both gateways. | The share id on both rows. |
| No provider prompt bytes at the recipient | The answer filter; tasks store ids only. | The leak corpus run over two installs. |

The depth rule counts the remote chain's opaque links toward the 8-link cap, so a loop across installs is still
bounded.

## Checks

```bash
cargo test -p cc-a2a && cargo test -p cc-catalog && cargo test -p cc-identity
python -m pytest python/tests/test_a2a_gate_core.py python/tests/test_a2a_gateway.py \
  python/tests/test_a2a_push.py python/tests/test_a2a_prober.py python/tests/test_proxy_a2a_gateway.py -q
# need CC_TEST_POSTGRES_DSN (a scratch database, never ccdb)
python -m pytest python/tests/test_a2a_store_pg.py python/tests/test_a2a_delegation.py \
  python/tests/test_a2a_gateway_api_pg.py -q
```

Demo 2 (`demo/c3/a2a_handoff.py`, governed A2A handoffs across two replicas, with the honesty gate that runs the same
number straight to the fake agents) needs a scratch Postgres server and never uses `ccdb`:

```bash
python demo/c3/a2a_handoff.py --base-dsn postgresql://user:pw@localhost:5432/postgres   # or CC_TEST_POSTGRES_DSN
python -m pytest python/tests/test_c3_demos.py -k a2a_handoff -q
```
