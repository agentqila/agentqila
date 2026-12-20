# Running AgentQila safely

Two promises: nobody who can reach the dashboard can read your data or change settings without signing in with a
password that is not a default; and the proxy does not keep your prompts, responses or tool output on disk unless you
ask it to, and then only redacted. This page also lists what the fixes do not cover (see "Known limits").

## On your own machine (the default)

`cc-dashboard` binds `127.0.0.1`. On the first start it prints one line to its console:

```
  Dashboard admin password (shown once): <random>
```

Sign in as `admin` with that password. The password is stored hashed (scrypt) in
`~/.context-compiler/dashboard-users.json` and the token-signing secret in `~/.context-compiler/dashboard-secret.key`,
so sign-ins survive restarts. Override the locations with `CC_DASHBOARD_USERS_PATH` and `CC_DASHBOARD_SECRET_PATH`.
On Linux and macOS both files are created owner-only (mode 0600). On Windows they inherit the permissions of your
user profile; nothing else restricts them.

Lost the password? Run `cc-dashboard --reset-admin-password` on the same machine; it prints a new one. Tokens issued
before the reset stay valid until they expire (`CC_TOKEN_EXPIRY_HOURS`, default 24). Prefer your own password? Set
`CC_ADMIN_PASSWORD`; it is then the admin password on every start. Default passwords such as `admin` are refused.

A proxy on the same machine pushes live events without a token. Loopback names (`localhost`, `127.0.0.1`, `[::1]`)
are accepted in the `Host` header on any port. If you bind another loopback address (for example
`--host 127.0.0.5`) list the name browsers use in `CC_DASHBOARD_ALLOWED_HOSTS`.

## The proxy's listen address

`CC_PROXY_HOST` sets where the proxy listens. Default `127.0.0.1` (this machine only). Only IPv4 is supported; an IPv6
literal makes the proxy exit with a message. Any non-loopback value logs a warning at start: the proxy has no sign-in
of its own, so anyone who can reach that address can send requests through it.

## A shared install (a team server)

Binding a non-loopback address (`--host 0.0.0.0`) is refused, with exit code 2 and every problem listed, unless:

| Setting | Requirement |
|---|---|
| `CC_ADMIN_PASSWORD` | 12+ characters, not a default password |
| `CC_SECRET_KEY` | 32+ random characters (or an existing `CC_DASHBOARD_SECRET_PATH` file); every instance uses the same one |
| `CC_DASHBOARD_ALLOWED_HOSTS` | comma list of the host names browsers use (`name` matches any port, `name:port` only that port; no wildcards). Requests with any other `Host` are refused (DNS-rebinding defence) |
| `CC_DASHBOARD_API_KEY` | optional; 32+ characters; acts as `admin` |
| `CC_DASHBOARD_PUSH_TOKEN` | optional; 32+ characters; set the same value on proxies on other machines so their live events are accepted |

Also for a shared install:

- Put HTTPS in front (`--ssl-cert` / `--ssl-key`, or a reverse proxy). Remote pushers must use `https://`: the push
  token travels as a Bearer header and is readable on plain http.
- Behind a TLS-terminating reverse proxy the sign-in cookie is not marked Secure and the live WebSocket is refused (an
  `https` Origin against a `ws` connection). It fails closed: the page loads, live breakpoints do not connect.
- Requests that arrive with a forwarding header (`Forwarded`, `X-Forwarded-For`, `X-Real-IP`) are never treated as local.
- CORS is off unless `CC_DASHBOARD_CORS_ORIGINS` lists origins.
- `CC_DASHBOARD_HOST` sets the bind address the dashboard assumes when it is embedded with `create_app()` instead of
  started by `cc-dashboard`.
- `CC_DASHBOARD_READ_ONLY=1` makes the dashboard refuse database writes (including restore and
  `--redact-legacy-content`).
- `CC_HANDOFF_MODE=shared` makes agent-to-agent handoffs refuse old unsigned context packages (a single-user install
  accepts them with a warning). Governed handoffs are signed with the key in `~/.context-compiler/handoff.key`
  (`CC_HANDOFF_KEY_PATH`; 64 hex characters), created with user-only permissions on first use; every process of a project
  must read the same file, and each process holds its own replay and blocked sets. Any value other than `local` or `shared` is treated as `shared`. What governed handoffs do and do not
  protect, the key, the caps and the operator action are in [governed-handoff.md](governed-handoff.md).

Docker: `Dockerfile.dashboard` is a two-stage build — a Rust toolchain image (`rust:1.97-slim`, tracking the
workspace's own `RUST_TOOLCHAIN` in `.github/workflows/ci.yml`, not an arbitrary older tag) builds the
`context_compiler` wheel with maturin (the whole repo is needed for this, since `cc-python`'s binding depends on
the rest of the Cargo workspace), and a plain `python:3.13-slim` image installs that wheel with the `dashboard`
extra. The single-stage version this replaced only copied `python/` and pip-installed loose dependencies: it
never built `context_compiler._core` and never installed the package itself, so its `CMD` could not import it.
The wheel is tagged with whatever CPython the builder's Debian base ships as `python3` (3.13, as of `rust:1.97-slim`);
the runtime stage's own Python image must stay on the same version, or pip refuses the wheel outright (caught once by
CI's own `docker build`, not by local replication — see the Dockerfile's own comment).
`docker-compose.yml` passes `CC_SECRET_KEY`, `CC_ADMIN_PASSWORD` and `CC_DASHBOARD_PUSH_TOKEN` through as `${VAR:-}`
(empty when unset), sets `CC_DASHBOARD_ALLOWED_HOSTS` to `localhost,127.0.0.1` when you do not set it, and keeps
users in a volume (`CC_DASHBOARD_USERS_PATH=/data/dashboard-users.json`). The compose file also still uses the
Postgres credentials `cc` / `cc`.

Verified two ways: locally, by replicating the two build steps directly without Docker itself (`maturin build
--release` producing the wheel; `pip install` of that wheel into a clean virtualenv with no source tree on the
path; then running the image's exact `CMD` against that clean install, bound to a real Postgres database, and
confirming it serves `200`) — this environment has no usable Docker daemon; and in CI (`.github/workflows/ci.yml`,
job `docker`), which does have one: it runs an actual `docker build` of this Dockerfile, starts the resulting
image against a real Postgres service container in shared mode, polls it for an actual `200`, then writes a row,
restarts the container from the same image against the same database (a redeploy, not a cold start), and checks
the row and the full table set are both still there. That proves a restart/redeploy is safe; it is not yet a true
old-release-to-new-release migration test, since no tag has been built from this branch yet to build an older
image from (see pilot-readiness.md item 7) — that check is still owed once a first release
exists.

## Namespaces: one install, several teams (shared mode)

`CC_INSTALL_MODE` chooses how the dashboard scopes what people see:

| Value | When | What it does |
|---|---|---|
| unset | default | `local` on a loopback bind, `shared` on any other bind |
| `local` | one person on their own machine | one implicit organization, catalog and namespace; no scope checks; nothing new to sign in to. Refused on a non-loopback bind |
| `shared` | a team server or Docker | Organization > Catalog > Namespace; every read is scoped by grants |
| anything else | | treated as `shared` (the stricter reading) |

**Workspaces in local mode (`CC_LOCAL_WORKSPACES`, default on).** A local install has one organization and local
password accounts, and also the workspace hierarchy: departments, any number of workspaces, workspace members and
admins, delegated administration. The dashboard `admin` role is the organization admin and reaches every workspace;
any other account needs a membership (every active local account is made a member of `ws_default` the first time the
install starts with this on, new accounts join it when they are created, the oldest admin account becomes its
workspace admin, tokens are left alone). The Account console (`account` routes) is the `admin` role's in local mode
in every case. Workspaces organize and scope delegated admins here; they do not isolate one admin from another
workspace (there is no row-level tenant role in local mode). Identity providers (SSO, SCIM, OAuth, SAML, workload
identity, break-glass), connectors, gateways, the data plane and more than one organization stay shared-only and say
so. `CC_LOCAL_WORKSPACES=off` (or `0`, `false`, `no`) restores the single implicit workspace; it is read once at
start (Settings > Configuration shows it, a change applies after a restart) and a shared install ignores it.

**The dashboard in a local install with workspaces.** The dashboard asks `GET /api/catalog/context`; when it answers
`workspace_ui: true` (a local install with the flag on) it draws the same shell as a shared install: the workspace area at
`/w/<workspace>/...` with the workspace switcher in the top bar (it always shows the current workspace and lists all of them,
with *New workspace* for the administrator) and the Account area at `/account/...` (Workspaces, Departments, Users, Roles,
Access reviews, Groups, Collections, Tokens, Cost, Audit, Control tower, Settings). There is no sign-in provider UI and no
organization switcher. Every old URL keeps working: an unprefixed page URL such as `/runs` or `/catalog` opens the same page in
the default workspace, `/admin/*`, `/control-tower` and `/settings/*` keep their address, and a flag that is off (or an older server
without the field) leaves the dashboard exactly as it was. A non-administrator account has no Account area: its pages explain that
the server refuses them (`403 account_only`). Pages whose backend is shared-only (Identity, Connectors, Gateways, Data plane,
Applications, Projects) say why from the server's refusal `code` instead of a blanket message, and the Workspaces and
Departments pages say that these levels organize and budget work but are not a security boundary. Workspace tokens are recorded
but the proxy does not enforce them yet.

In shared mode:

- **Grants** give a user `browse` (see that a node exists), `read` (runs, metrics, counts), `content` (stored text)
  or `manage` on a catalog or namespace and everything below it. A grant never gives more than the user's role:
  a `viewer` reads at most, an `operator` also sees content, an `admin` manages the whole organization. The
  decisions are made in Rust (`crates/cc-catalog`).
- **Runs** belong to a namespace when an admin assigns them (Admin > Namespaces > Assign runs, or
  `POST /api/admin/catalog/namespaces/{namespace_id}/runs`); a subagent follows its parent. A run nobody assigned,
  including every run recorded before this release, is in Legacy / Unassigned, which only admins see.
- **Scoped routes:** the Runs list shows only runs in namespaces the user may read, within the scope chosen in the
  header (sent as `X-CC-Scope`); a run in another namespace answers 404, exactly like a run that does not exist.
- **Org-wide views** (Overview, Guard, traces, the live stream and every other page not yet scoped) answer 403
  `org_wide_view` to anyone without org-level read, so in practice to non-admins. They are scoped one by one in
  later releases.
- Without a database every scoped read is refused (`scope_unavailable`); nothing falls back to unscoped.
- `CC_HANDOFF_MODE` follows `CC_INSTALL_MODE` when it is not set itself.

### Asset grants (shared mode)

A grant can also name one **asset** (`asset_...`) instead of a catalog or namespace: an org admin sets it with
`PUT /api/admin/catalog/grants` (`{"principal", "scope": "<asset id>", "privilege"}`; managing a grant on an asset
needs `manage` on its schema, an unknown asset is 404, an asset of a connector's catalog is 409 `connector_owned`),
and the Databricks mirror writes one for each per-object `read` ([connectors.md](connectors.md)). Decisions are
Rust's (cc-catalog contract 5). Local mode has no asset grants.

- **What it opens (`asset_decide`).** The asset is allowed when its schema allows the need, or when the principal's
  own grant on that asset (or a group's) is at least the need. Every check of a schema decision still applies: a
  member of the workspace, the asset's catalog bound to the workspace (a grant in an unbound catalog gives nothing
  there), an active workspace, and the cap of the role (a `viewer` reads at most) and of a `read_only` binding. In a
  delegation chain every link must be allowed. An allowing asset grant answers `reason: grant` with the asset as the
  source. The asset page (`GET /api/catalog/assets/{id}`) and search ask this question with `read`.
- **It never widens the schema.** Every decision on a namespace, catalog or organization (`decide`, `ws_decide`,
  `effective`) is exactly what it was without the grant: no sibling asset, no runs, spend or totals of the schema.
- **Names on the way to it.** A schema holding an asset the principal has a grant on shows in the explorer tree at
  `browse`, with its catalog as the path to it: names only. An org admin's view is unchanged (it sees everything
  already).
- **The schema's asset list.** On a schema it cannot read as a whole, the principal sees exactly the assets its own
  grants open (`assets_visible`): the schema page lists those (an Assets tab with no other tab), and search finds
  only those.
- **Tools.** A grant of `read` or more on a tool registration's asset lets that principal use that one tool, in the
  proxy's tool gate and in the dashboard's tool verdicts alike; every link of a chain needs it. An MCP server
  attached whole still passes only if every tool it could expose would pass. Tool verdicts are per tool name: when two registrations share a name, a grant on either one's asset
  passes the name (as the proxy does).
- **Removal.** Revoking (`DELETE /api/admin/catalog/grants?principal=&scope=<asset id>`) withdraws access like any
  revoke. Unregistering a tool, or a connector removing an object, deletes the grants on that asset with it.

### Try shared mode on your machine

One command starts a dashboard in shared mode on a scratch database (`cc_shared_trial` on a throwaway Postgres, never
`ccdb`), with Finance and Support catalogs, synthetic runs and four ready sign-ins (`admin`, `finance`, `support`,
`auditor`; random passwords printed at start):

```
docker run -d --rm --name cc-c3-pg -e POSTGRES_PASSWORD=cc_throwaway -p 55441:5432 postgres:16-alpine
python demo/c3/shared_trial.py            # then open http://127.0.0.1:8752/
```

`--port` changes the port (8741, 8751 and 8760 are refused), `--base-dsn` names another server, `--keep` keeps the
database between runs. Ctrl+C stops it and drops the database and the temporary users file.

## Workspaces and workspace tokens (shared mode)

Teams work in workspaces (members, bound catalogs, a runs schema); see the README's "Workspaces and tokens" for
setup and client snippets. What the proxy does with a request in shared mode:

| Situation | Answer |
|---|---|
| No workspace token | 401 `credential_required` (org setting `unattributed_requests = flag`: forwarded and recorded `unattributed` in Default; a client `x-api-key` provider key only with `allow_client_provider_keys`, else 401 `client_provider_key`) |
| Valid token | token removed, provider key injected, run recorded with its workspace and principal |
| Malformed token, unknown id, wrong secret | 401 `invalid_credential` (one code, the same work) |
| Revoked / expired | 401 `token_revoked` / `token_expired` |
| Owner disabled, no longer a member, workspace archived | 401 `principal_disabled` / `not_a_member` / `workspace_archived` |
| Two different tokens in one request | 401 `ambiguous_credential` |
| No provider key configured for the path | 503 `provider_key_missing` |
| Database unreachable and no usable cache | 503 `attribution_unavailable` (never forwarded unattributed) |
| More than 20 failures per minute from one address | 429 `too_many_auth_failures`, `Retry-After: 60` (counted per replica) |
| `X-CC-Project` names a project you cannot enter (unknown, another workspace's, someone else's personal project, or one you are not a member of) | 403 `project_not_permitted` (one answer for all of these) |
| `X-CC-Project` names an archived project and you pass the membership checks | 403 `project_archived` (anyone else gets `project_not_permitted`, so an archived project does not leak) |
| `X-CC-Conversation` longer than 64 characters or outside `A-Z a-z 0-9 _ . : -` | 400 `invalid_conversation` |

- A token secret is 256 random bits, shown once, stored only as a SHA-256 hash and never logged, forwarded or
  written anywhere else; records hold the token id or prefix at most. Every token expires.
- Revocation is acknowledged: a revoke, member removal, user disable or workspace archive notifies every proxy
  replica in the same transaction and returns `pending: 0` once every live replica has cleared its cache. A replica
  whose listener is unhealthy does not use its cache.
- A token is created only if it would pass the check at use: an org admin who is not a member gets 403
  `not_a_member` on that workspace's token page. Org admins still manage every workspace.
- Users created after the migration to workspaces are not members of Default until an admin adds them. Disabling or
  deleting a user withdraws their principal first; if that fails, the call fails and nothing changes, so a user is
  never shown disabled while their tokens still work.

## Tool filtering (shared mode)

An org admin registers tools and MCP servers (README, "Governing tools"); the proxy then removes every tool the
request's principal may not use in its workspace before the provider sees the request, and replaces any call to such
a tool in the reply. Every decision is made in Rust (`cc-catalog`: `tool_filter`, `server_filter`, the tool gate);
the proxy only moves bytes. Filtering is **in force** while the org has a registered tool or the policy
`unregistered_tools = withhold`. Local mode builds no gate.

| Situation | Answer |
|---|---|
| Some tools withheld | forwarded without them (permitted entries keep their bytes and order); a `request` decision row per withheld tool |
| `tool_choice` / `function_call` forces a withheld tool | 403 `tool_not_permitted`; nothing forwarded |
| `tools` not a list, an entry without a name, or more than **4,096** entries in `tools`, `functions` and `mcp_servers` together (counted on the bytes before parsing) | 400 `invalid_tools` |
| A tool field (`tools`, `tool_choice`, `functions`, `function_call`, `mcp_servers`) named twice at the top level, in any spelling (`\u` escapes, UTF-16 bodies) | 400 `invalid_tools`: a provider that keeps the first value would see a list the gate never saw |
| A request body with a `Content-Encoding` (gzip, br, ...) while filtering is in force | 400 `invalid_tools`: an encoded body hides its tool fields |
| A body that is not JSON but may spell a tool field, while in force | 400 `invalid_tools` |
| Batch endpoints, any other path with a tool field, or a filtered path spelled so that an upstream may normalise it to a filtered or batch path (`%2F` or other escapes, `;` parameters, `.` / `..` or empty segments, another case), while in force | 403 `tool_filtering_unsupported_path` |
| No usable policy snapshot or principal facts (database down, cache unusable), or an engine error, and the request has tool fields | 503 `tool_policy_unavailable`; nothing forwarded |
| The model calls a withheld tool (also a tool the request never declared, a server-side or MCP tool call) | the call is replaced by a text notice naming only the tool and the reason; the stop reason ends the turn; a `reply` decision row |
| A reply the gate cannot check (unparseable with a tool-call field, or encoded although the proxy asked for identity) | 502 `tool_gate_error` (Anthropic error type `api_error`); the upstream reply is never forwarded |
| A stream event the gate cannot parse, or an inconsistent stream | from then on every tool-call start is replaced (reason `gate_error`); text passes |

Error bodies take the client's shape: Anthropic `{"type": "error", "error": {"type": "permission_error" (403) |
"invalid_request_error" (400) | "api_error" (502), "message": "AgentQila: <code>"}}`; OpenAI `{"error":
{"message", "type": "invalid_request_error", "code": "<code>"}}`.

- **Request bodies.** A `Transfer-Encoding: chunked` body is decoded before the gate and forwarded with a
  Content-Length; another transfer coding is 411, a malformed chunked body 400, and nothing is forwarded. The proxy
  always sends `Accept-Encoding: identity` upstream (replacing the client's header in any spelling), so a reply can be
  gated.
- **Server-side and MCP calls.** Anthropic `server_tool_use`, `mcp_tool_use` (`mcp__<server>__<tool>`) and OpenAI
  Responses `mcp_call`, custom tool calls and `mcp_list_tools` are gated like client calls; the matching
  `*_tool_result` block of a withheld Anthropic call is replaced by the same notice. A whole attached MCP server
  (`mcp_servers`, `mcp_toolset`, Responses `mcp` without `allowed_tools`) passes only if every tool it could expose
  would pass.
- **Exact, case-sensitive keys.** A tool is matched by its exact name (`Refund_Payment` is not `refund_payment`).
  The client executes tools, so a client that renames a tool is outside the gate's reach; register every name you
  mean to govern.
- **Unattributed** (flagged) requests use no grants: every registered tool is withheld (`no_principal`).
- **Revocation.** Registering or unregistering a tool, revoking or lowering a grant and setting the policy to
  `withhold` notify every replica in the same transaction; after `pending: 0` the next request is filtered on all of
  them. A replica whose listener is unhealthy re-checks the policy version on every request with tools.
- **Content-free records.** `cc_tool_access_decisions` rows (withheld and refused only) and `cc_tool_access_minutes`
  counts hold ids, the tool name and codes: never arguments, descriptions or schemas. Members see their own rows;
  workspace admins see all rows of the workspace.
- **Registrations that govern nothing.** A legacy `mcp_server` asset whose name breaks the naming rule is skipped
  (Account > Tools shows "skipped"); its tools count as unregistered.
- **Limits.** A client may still run a tool on its own, not through the model; tool calls already in the history are
  not edited. Grants are per schema (or catalog), or per tool with an [asset grant](#asset-grants-shared-mode) on the
  registration.

## Workspace budgets (shared mode)

An org admin gives a workspace a monthly USD budget (README, "Cost and budgets"). Every decision is made in Rust
(`cc-rules` `budget.rs`: the UTC month, the price of a reply, the verdict, the warning-once rule, staleness, the fail
mode, the forecast); the proxy only carries out the answer. The check runs in shared mode, after the tool filter and
before compression and the guard, for every counted POST with an identity (a token, or a flagged unattributed request,
charged to Default). Local mode builds no budget book and no sync thread.

| Situation | Answer | Recorded |
|---|---|---|
| No budget, or below `warn_pct` | forwarded, bytes unchanged | trace step `budget` `passed` |
| At `warn_pct` (default 80%), or past the limit with `enforce = warn` | forwarded, bytes unchanged | step `warned` (`budget_warning` / `budget_exceeded`); once per replica per workspace and month a guard event of kind `budget` (live toast); a per-minute count |
| Limit reached with `enforce = block` | 400 `budget_exhausted`, `x-should-retry: false`; nothing forwarded | step `blocked`; guard event once per replica and month; count |
| Counters not read for more than 5 s, `cost_rules_fail = open` (the default) | forwarded unchanged | step `warned`, reason `budget_unknown`; event once; count |
| Counters not read for more than 5 s, `cost_rules_fail = closed` | 503 `budget_unavailable`, `Retry-After: 5`; nothing forwarded | step `blocked`; count |
| Engine error in the check | as the line above for the org's mode | step `error` |
| A workspace known to have reached a blocking limit, counters failing (either mode) | 400 `budget_exhausted` for the rest of the month | as a block |
| `count_tokens` (judged on the normalised path) | never refused, never charged | step `skipped` |

Error bodies take the client's shape: Anthropic `{"type": "error", "error": {"type": "invalid_request_error" (400) |
"api_error" (503), "message": ...}}`; OpenAI `{"error": {"message", "type": "invalid_request_error" | "server_error",
"code": "budget_exhausted" | "budget_unavailable"}}`. The message is built in Rust from ids and numbers: the
workspace name (zero-width and bidi characters removed), the amounts, the period, the reset time and "An org admin can
raise it in Account › Cost". It never quotes the request.

- **Sticky exhaustion.** The book keeps the highest spend it has seen for each workspace and month as a floor. Counters
  that fail, a switch to `open`, a rebuilt book or a time that is not a finite number never unblock a workspace that
  reached a blocking limit; only raising the limit above the spend (or switching that budget to `warn`) does. Before
  its first successful load a replica answers the fail mode, never "no budget".
- **Who decides.** Only org admins set, change or remove a budget or the fail switch (`config` on `/api/account/*`);
  every write is an audit row (`budget.set`, `budget.delete`, `cost_settings.set` with old and new values). Members
  read their own workspace's budget (`GET /api/w/<workspace>/budget`); another workspace's id answers 404.
- **Shared counter.** Each replica adds its spend to its own `cc_budget_ledger` row and reads every row back every 0.9
  s, in one transaction with a 1 s statement timeout. A flush that fails before its commit restores the deltas; a lost
  commit acknowledgement re-sends them once (over-count, never under-count). Spend reaches the other replicas within
  1.8 s plus the duration of each replica's tick (within 2 s while ticks take under 0.1 s, as on a fast database).
- **Overshoot.** A request is admitted on the spend already charged, not on its estimated cost, so a blocking budget
  can be overshot by the cost of requests in flight plus 2 s of the workspace's traffic on the other replicas.
- **Content-free records.** Budget trace steps (`{workspace, period, spent_usd, limit_usd, pct, reason, stale_s}`),
  `cc_budget_events` (per-minute counts), `cc_budget_ledger` (micro-dollars and request counts) and the guard events
  hold ids and numbers only. `/__cc_status.budgets` shows `enabled`, `fail`, `synced_age_s`, `sync_errors`, each
  budget's status, `unflushed_usd` and outcome counts.
- **Limits.** See "Known limits" below and the changelog: a team calling a provider directly with its own key
  bypasses budgets (an embedded SDK holds its own provider key: see "Embedded SDK"); batch results are not charged.

## Behind a reverse proxy: client addresses (`CC_TRUSTED_PROXIES`)

The sign-in throttle (10 failures a minute per client address and per account name), the request rate limit and the
audit `ip_address` use the **TCP peer address** by default. Behind a reverse proxy that is the proxy, so everybody behind
it shares one bucket. Set `CC_TRUSTED_PROXIES` to a comma or space separated list of addresses and CIDRs (for example
`10.0.0.0/8, 192.168.1.5`) and the dashboard believes `X-Forwarded-For` (else `Forwarded: for=`) **only when the direct peer
is in that list**: the hops are read from the right (the side your own proxies append to), trusted hops are skipped and
the first untrusted address is the client. A peer outside the list can send whatever headers it likes; they are ignored.
A hop that is not an IP address stops the walk and the last vouched address is used. Unset or empty (the default) is
today's behaviour. A bad entry refuses the start. Your proxy must append the real peer address to `X-Forwarded-For`
(nginx: `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`) and must be the only way to reach the dashboard.
The decision is made in the Rust core (`cc_catalog::TrustedProxies`).

## Outbound calls behind a corporate proxy (`CC_OUTBOUND_PROXY`)

Webhooks, connectors and SSO calls go direct by default and never use `HTTP_PROXY` / `HTTPS_PROXY` (a proxy that resolves
names itself would defeat the DNS pinning). Where only a proxy reaches the internet, set `CC_OUTBOUND_PROXY` to
`http://proxy:3128` or `https://proxy:3129` (optional `user:password@`). The destination is still validated and resolved
by the server; the proxy only ever receives the **validated IP**: HTTPS uses `CONNECT <ip>:<port>` and the TLS handshake
inside the tunnel checks the certificate against the URL's host name; plain HTTP is sent with the IP as the request target and the
name in `Host`. The proxy address is checked once at start (http or https, a host, not link-local, unspecified,
multicast or a metadata name; loopback and private are fine), and a bad value refuses the start. `NO_PROXY` (exact names,
`.suffix`, `*`) sends those hosts direct through the same destination rules, so it only narrows what the proxy sees.

## Roles

Every dashboard route declares one permission; a route without one is refused for everyone. Accounts are created by
an admin (`POST /api/auth/users`).

| Role | Permissions | In practice |
|---|---|---|
| `viewer` | `read`, `token` | metrics, runs, costs, guard and rule status; no stored text |
| `operator` | `read`, `content`, `write`, `export`, `token` | also stored text and transcripts, playground, datasets, annotations, stopping a run |
| `admin` | `read`, `content`, `write`, `delete`, `export`, `config`, `users`, `audit`, `restore`, `push`, `token`, `privacy_reident_request`, `privacy_reident_read` | also settings, rules, channels, purge, users, the audit log, restoring originals, asking to re-identify a pseudonymised person and listing those requests |
| `custodian` | `privacy_reident_read`, `privacy_reident_approve`, `privacy_reident_release` | approves and releases re-identification requests (`/api/privacy/reident`); an admin is not a custodian and cannot approve or release |
| `pusher` | `push` | not an account: the push token, or a proxy on the same machine |

Permissions are registered actions in the Rust core (`cc-catalog` action registry); the dashboard asks the core
(`decide`) and never compares a role. Finer action names carry the same requirements as the coarse ones above and
grant nothing new: `content.view` (= `content`), `content.restore` (= `restore`), `audit.read` (= `audit`),
`session.stop` (= `write`), `budget.edit`, `rules.edit` and `partners.manage` (= `config`), `grants.manage` and
`identity.manage` (= `users`), `features.manage` (switch features on and off, request and approve risky switches),
`reconcile.manage` (import a provider usage export and read the reconciliation), `judges.author` (create and edit judge
definitions) and `judges.approve` (approve judge definitions and set judge policy), all four = `config`, and the debug actions `run.debug.list` (= `read`), `run.debug.list_content`
(= `content`) and `run.debug.control` (admin, `manage`). `GET /api/auth/permissions` lists the actions the signed-in
role holds; the dashboard draws its controls from that list.

Things to know about roles:

- `token` lets an account hold a workspace access token (`/account/tokens`) for a workspace it is a member of. Reads
  stay capped by the role; model use is gated by membership.
- Server-sent events (`/api/events`) reach every holder of `read`. Span-start events carry `metadata.prompt`, a preview of
  up to 200 characters with secrets and PII replaced one-way (`[EMAIL_1]`); every holder of `read` receives it on
  `/api/events`.
- `/api/runs/{id}/timeline` still shows span prompts to viewers until the storage work in Stage 2.3.
- A browser signed in with an API key (not a user token) gets no live stream: the stream cookie is set only at token
  sign-in.
- Restore and Verify are admin-only. They have no dedicated rate limit, but they fall under the general per-IP limit
  (5000 requests a minute).
- Restore is an API-only admin action, with no button in the UI: `POST /api/content/{packet_id}/restore` with a JSON
  body `{"reason": "..."}`.

### Audit log

Every write (allowed or refused) and every refused signed-in request is written to the audit log with who did it
(`actor`), except pushes (by design). A sign-out of a verified token is a `logout` row. Breakpoint resumes over the WebSocket are recorded as
`breakpoint_resume` (the edited text is never logged). The actor is a user name, `api-key`, `push-token` or `anonymous`. Rows from before this change say `unknown`.
Anonymous read and WebSocket refusals are grouped per (address, route, minute) with a count (anonymous write refusals are individual rows); if the dashboard stops before a group's
last summary is written, that summary is lost. Failed sign-ins are individual rows for the first 5 per address per
minute. HTTP 429 refusals are not audited (the rate limiter bounds them).

### Audit chain

Each audit row is hash-linked to the one before it (one chain per organization; a local install has one), so a changed,
removed, inserted or swapped row is found by `agentqila db audit-verify` or `GET /api/audit/verify` (admin or auditor;
one walk at a time, the answer reused for 15 s). What it proves and what it does not (a database superuser rewriting
the table and the chain's head together unless the head is anchored elsewhere; events that were never written;
rows from before the chain, reported as an unverified prefix) is in `docs/audit-log-integrity.md`, with the upgrade
order, `audit-protect` and how to anchor the head. Each append holds its chain's head row until the surrounding
transaction commits, so audit writes of one organization queue behind each other for at most 10 s; code that audits
inside a long transaction appends right before its commit.

### The browser session is an HttpOnly cookie

A sign-in sets two cookies that script cannot read: `cc_session` (the live stream and the sign-out call, each on its own path) and `cc_api`
(every API call, on `/api` and `/v1`). Both are `HttpOnly`, `SameSite=Strict`, and `Secure` when the public URL is https. The dashboard page
keeps no token in local storage (a token an older version stored there is dropped at the first load), so an injected script has nothing to steal.

A call that authenticates by the cookie and **changes** something (anything but GET, HEAD or OPTIONS) must also carry `X-CC-CSRF: 1`, and its
`Origin`, when the browser sends one, must be this server. A cross-site page can neither send a `Strict` cookie nor add that header. A call
with an `Authorization: Bearer` header (a script, a personal API key) needs neither, and the header wins when both are present. Signing out
clears the cookies and revokes the token.

Known limits of the cookie session (found in the independent review): browsers do not scope cookies by port, so the `cc_api` cookie
is also sent to any other service on the same host name under `/api` and `/v1`. The proxy removes `cc_api` and `cc_session` from the
`Cookie` header before it forwards a request to a provider, but give the dashboard its own host name (or use a `__Host-` cookie behind
https) when other local services share it. Never add an origin you do not control to `CC_DASHBOARD_CORS_ORIGINS`: the CSRF header
is only a safeguard while cross-origin requests are not allowed credentials.

### Personal API keys

A signed-in person can mint their own API keys on the Profile page (`GET`, `POST /api/profile/api-keys`, `DELETE /api/profile/api-keys/{key_id}`)
to call the dashboard API from a script without a password or a session token. The rules:

- The key looks like `aqk_<id>_<secret>`. It is shown once, when it is created. Only the SHA-256 of the secret is stored (in the users file).
- A key acts as its account, with the role the account has **at that request**, and it carries no wider access than the person has.
  A key ends together with the sessions it was made beside: a password reset, a role change, a deactivation or "end other sessions"
  raises the account's session version, and every key made before that stops working (mint a new one). A deactivated account's keys
  do not come back when the account is switched on again.
- Each key has an expiry (30, 90 or 365 days, or none). At most 10 keys per account. Revoking one takes effect on the next request.
- A key cannot create another key, change the password or end sessions (`403 sign_in_required`: those routes issue credentials), so a leaked key cannot renew itself or swap itself for a session; creating and revoking are audited
  (`api_key_create`, `api_key_revoke`).
- Keys bypass the sign-in second factor, as any personal token does: treat one like a password.
- The shared `CC_DASHBOARD_API_KEY` is unchanged. It still acts as `admin` and belongs to no person; prefer personal keys, which are
  attributable and revocable one by one.

## What is stored

| | Default | When you turn it on |
|---|---|---|
| Embedded SDK content (`cc_content`, `cc_embedded_content`) | not uploaded, not stored | the control plane's settings allow storage (above) **and** the privacy mode is not Sealed: the newest message and the whole reply of each call, redacted before upload, stored under the privacy mode (redacted or ciphertext), never restorable |
| Prompts, responses, tool output (`cc_content`) | not stored by the proxy | `CC_PROXY_STORE_CONTENT=1`: stored redacted (PII and secrets replaced). With the PII vault on (the default), `CC_ENCRYPTION_KEY` and a database, PII is stored as vault tokens whose values are kept only encrypted; secrets are always redacted, never kept |
| Proxy debug log | off | `CC_PROXY_DEBUG_LOG=1` writes `demo/cc_proxy_debug.redacted.log` (or `CC_PROXY_DEBUG_LOG=<path>`): redacted, rotated at `CC_PROXY_DEBUG_LOG_MAX_MB` (default 50) with 3 backups |
| Metrics (tokens, costs, timings, runs) | stored | n/a |
| Run titles (`cc_runs.title`) and the turn prompt preview (`cc_spans.metadata.prompt`, at most 200 characters) | stored, taken from the prompt with secrets and PII replaced one-way | n/a |
| Online CBE evaluations (`cc_cbe_evaluations`) | scores, counts, flags and labels only: no concepts, entities or matched text (`cc_observe::cbe::content_free_breakdown`) | `CC_PROXY_STORE_CONTENT=1`: the full breakdown, secrets redacted |
| PII vault key | `~/.context-compiler/vault.key`, created owner-only on first start (`CC_VAULT_KEY_PATH`, or `CC_VAULT_KEY` instead) | `CC_VAULT=0`: no key, no vault |
| PII values the request vault holds | memory only, for the one request, never written | n/a |
| Content moderation records | counts, categories, severities and rule references only; never the matched text | n/a |
| Prompt versions (`cc_prompt_versions`, prompt scoring) | not stored: prompt scoring is off | `"prompt_scoring": {"enabled": true}` in `cc.config.json`: the system, domain and user prompt text of each request, with secrets redacted (PII is not replaced), whatever `CC_PROXY_STORE_CONTENT` says |
| Gateway registrations, records and costs (`cc_gateways`, `cc_gateway_workspace_keys`, `cc_gateway_keys`, `cc_request_gateways`, `cc_gateway_costs`, `cc_gateway_reconciliations`) | shared mode: admin-typed names and URLs, credential **references** (never values), ids, token counts, micro-dollar costs, class codes; the gateways' logs are filtered to those fields before anything is stored. Kept 90 days, fixed | n/a |
| Compile checkpoint (`~/.context-compiler/checkpoint/`, or `cc_checkpoint_conversations`, `cc_checkpoint_pins`, `cc_checkpoint_seen` in shared mode) | on: keyed digests, compression levels, sentence positions, ids, timestamps; never prompt text. Local key `~/.context-compiler/checkpoint.key`; shared mode needs `CC_CHECKPOINT_KEY`. Expires 2 h after a conversation's last request | `CC_PROXY_CHECKPOINT=0` turns it off |
| Observe-only ingest (OTLP traces and Bedrock `InvokeAgent` traces: `cc_runs`, `cc_llm_usage`, `cc_exec_events`, `cc_trace_steps`, `cc_otlp_spans_seen`, `cc_tool_access_decisions`) | model, token counts, server-priced cost, tool names, span and trace ids, timestamps, labels; no prompt, completion, tool input or tool output text: every content attribute is dropped in the Rust core before Python sees the batch. A Bedrock tool check stores a denied call's tool key and reason code only (never a parameter or session attribute). `cc_otlp_spans_seen` holds ids only, kept 30 days | the workspace content setting allows storage: content attributes pass through the same redaction and privacy mode as embedded content |
| Budgets, spend ledger, budget events (`cc_workspace_budgets`, `cc_cost_settings`, `cc_budget_ledger`, `cc_budget_events`, `cc_guard_event_workspaces`) | shared mode: limits, settings, micro-dollar totals per replica and per-minute counts; ids and numbers only | n/a |

Apps that use `cc_wrap` or `import context_compiler.auto` keep their own default (`store_content=True`), and what they
store is redacted the same way. `ContextInterceptor.content_store` holds redacted (or vault-tokenized) pairs, never
raw originals.

When nothing is stored, the dashboard's content panels say so instead of showing text.

### Content privacy modes (Standard, Encrypted, Sealed)

Settings > Content privacy (`GET` / `PUT /api/privacy-mode`). The mode decides what is kept of the text that the paths
above would store; it never turns storage on (`CC_PROXY_STORE_CONTENT` still does).

| Mode | What is stored | Restore |
|---|---|---|
| Standard | as the table above (redacted, or vault tokens) | per the vault, as before |
| Encrypted | AES-256-GCM ciphertext of the redacted text, under `CC_ENCRYPTION_KEY`, a fresh nonce per record (`ccenc1:` + base64). Secrets are still replaced one-way before encryption. No vault token is minted. The dashboard shows metadata only | by the key holder only; a wrong key or altered data is refused |
| Sealed | no text, not even encrypted: `[SEALED chars=N h=<12 hex>]`, a length and a keyed hash (BLAKE3, key derived from the installation key) | impossible by design |

- **Floor and override.** The organization sets a floor and holds the key. A workspace may choose a stricter mode,
  never a looser one (the API refuses it with `below_floor` and the reason). A run has no switch; `cc_runs.privacy_mode`
  records the mode it ran under (the strictest of its requests), and the run page shows it.
- **Weakening** (a looser floor, or a workspace moving to a less strict mode than its own earlier choice) needs the
  manage privilege (admin) and is written to the audit log (`privacy_mode_weaken`, with `from` and `to`) before it is
  applied; if the audit row cannot be written the change is refused. Tightening is logged as `privacy_mode_tighten`,
  refusals as `privacy_mode_refused`.
- **New content only.** A stricter mode applies to content written from then on. Stored content is not re-encrypted or
  sealed; that is a separate explicit action, not part of this release.
- **Where it applies.** `cc_content`; the other single-string columns that hold prompt text (`cc_prompt_versions.text`,
  the `quote` in `cc_prompt_scores.findings`) get ciphertext or the Sealed view; the short label columns
  (`cc_runs.title`, `cc_spans.metadata.prompt`) get the Sealed-style view in both modes because ciphertext does not fit
  their width; the proxy debug log and the decision-sample file keep lengths and hashes only (log) or nothing (samples).
  Text a person types into the dashboard (dataset rows, A/B queries, annotations) is not covered.
- **Honest limit.** The proxy sees plaintext in memory while it forwards a request. The modes control what is stored,
  not what a hostile host or a memory inspection can read. The key and matched values are never logged.
- `CC_PRIVACY_MODE` sets the floor for an install with no settings row or no database. Encrypted cannot be chosen until
  the key is set; with the key removed later, Encrypted stores nothing rather than plaintext.

### Tool commands: command head and opt-in capture

A shell tool call (Bash and similar) can leave two different records. They are separate switches.

| Level | What is kept | Default | Where |
|---|---|---|---|
| Command head | The executable and subcommand from a fixed allow-list (for example `cargo test`, `git push`), never an argument, path, flag value or secret. Heads come only from allow-listed segments: a chain keeps one head per allow-listed segment (at most 3), joined with ` ; `; other segments and shell wrappers (`bash -c`, `sh -c`, `cmd /c`) leave none. It is metadata, not content | On | `cc_spans.command_head` (NULL for other spans and older runs). The advisor uses it to name slow commands |
| Full command | The command text itself, scrubbed and stored as content | **Off** | `cc_content` with `source_type='tool_command'`, `packet_id` = the tool span id |

Full capture needs all of these: content storage on (`CC_PROXY_STORE_CONTENT=1`); the organization floor allows it
(`allow_tool_command_capture`); the workspace turned it on (`capture_tool_commands`). Both settings live in
`cc_privacy_settings` as nullable boolean columns; unset means off. Set them with `PUT /api/privacy-mode`
(`{scope, capture_tool_commands}` or `{scope: "org", allow_tool_command_capture}`), which needs the manage privilege
(admin). `GET /api/privacy-mode` returns `tool_command_capture`. There is no dashboard control for it yet. The proxy
caches the setting for about 3 seconds, so a change takes effect within that time; any error reading it counts as off.

- **Audit.** Every change writes an audit row: `tool_command_capture_enable`, `tool_command_capture_disable`,
  `tool_command_capture_floor_allow`, `tool_command_capture_floor_forbid`; a refusal (for example a workspace asking
  for more than the floor allows, `below_floor`) is `tool_command_capture_refused`. Rows hold no command text. Enabling
  and floor-allow are audit-first: if the audit row cannot be written the change is refused with 503. Disable and
  floor-forbid apply even when the audit log is down, because turning capture off must never be blocked.
- **What is stored.** The text is scrubbed first by a Rust scrubber (`[REDACTED_SECRET]` for credential-named flags
  (`--token=x`, `--password x`); `-u`/`--user` values that hold `user:password`, also attached (`-ubob:pw`); `-pX` attached
  to any tool; separate password flags, case-sensitive: `-p X` / `-p=X` for mysql, mariadb, sshpass and docker,
  `-a X` / `--pass X` for redis-cli, `-w X` for ldapsearch and the other ldap tools (an upper-case `-P` port and the
  psql / redis-cli `-p` port are kept); credential-named headers
  (`-H "X-Api-Key: x"`, `Cookie:`); credential-named JSON pairs (keys such as pass, passwd, password, token, secret,
  api_key), plain or shell-escaped (`{"password":"x"}`,
  `"{\"token\":\"x\"}"`); credential-named and upper-case environment assignments, also at the start of a quoted
  argument (`-d 'password=x'`); Authorization/Bearer/Basic values; URL user info; and key-shaped tokens), then checked
  by the secret guard (a blocked or unscannable command stores nothing), then written under the privacy mode current
  at capture time (a later mode change does not rewrite stored rows):
  Standard stores the redacted text (and stores nothing if a secret is still found), Encrypted stores ciphertext,
  Sealed stores only the `[SEALED chars=N h=...]` marker.
- **Reading it.** `GET /api/runs/{run_id}/tool-calls/{span_id}` returns the tool name and head to any reader of the
  run, and the command only with the `content` privilege. Sealed shows the marker only; Encrypted shows no text
  (the dashboard never decrypts).
- **Honest limit.** The scrubber is pattern-based. It over-redacts (for example any `-pX` attached value), but
  a positional secret with no flag name and no known prefix (`tool login bob hunter2`), a separate password flag for a
  tool not listed above (for example `psql` reads its password from the environment, not a flag), or a secret in an unusual quoting can still pass it; the secret guard and the storage gate are the second line, not a guarantee. Leave
  capture off where commands may carry such values. Only new commands are captured; the in-memory dashboard store is not written.

### Plan and todo text: opt-in capture

The plan and todo tools (`TodoWrite`, Codex `update_plan`, `ExitPlanMode`) leave two different records. They are
separate switches, and the second is **off** by default.

| Level | What is kept | Default | Where |
|---|---|---|---|
| Plan structure | Counts only: items, pending, in progress, completed, status codes per snapshot. No item text | On (once the proxy recorder is wired) | `cc_plan_snapshots` |
| Item text | The item titles, one per line, guarded and stored as content | **Off** | `cc_content` with `source_type='plan_text'`, `packet_id` = the plan tool span id |

Text capture needs all of these: content storage on (`CC_PROXY_STORE_CONTENT=1`); the organization floor allows it
(`allow_plan_text_capture`); the workspace turned it on (`capture_plan_text`). Both live in `cc_privacy_settings` as
nullable boolean columns (unset means off), through the same store, privilege and 3-second cache as the command
capture: `PUT /api/privacy-mode` with `{scope, capture_plan_text}` or `{scope: "org", allow_plan_text_capture}` (manage
privilege, admin); `GET /api/privacy-mode` returns `plan_text_capture`. One change per request.

- **Audit.** `plan_text_capture_enable`, `_disable`, `_floor_allow`, `_floor_forbid`, and `_refused` (for example
  `below_floor`). Rows hold no text. Enable and floor-allow are audit-first (503 when the row cannot be written);
  disable and floor-forbid apply even when the audit log is down.
- **What is stored.** The titles are scrubbed by the Rust credential scrubber (the one the command capture uses), pass the secret guard (an unscannable or blocked set stores nothing), then are written
  under the privacy mode current at capture time: Standard stores redacted text (and nothing if a secret is still
  found), Encrypted ciphertext, Sealed only the `[SEALED chars=N h=...]` marker. In Encrypted and Sealed modes there is no
  extra "drop it if a secret is still found" check (that one is Standard only): flagged text is stored as ciphertext or
  as the marker, never as readable text. Titles are scrubbed before they are cut at 200 characters. A value such as
  `sk-live-123456` is never stored raw. The capture never tokenizes into the PII vault, so these rows are never
  restorable.
- **Reading it.** `GET /api/runs/{run_id}/plan` adds `titles` and `titles_state` to each snapshot only for a principal
  with the `content` permission (everyone else gets `titles_state: "withheld"` and the same counts). Sealed and
  Encrypted rows never show text (`titles` is null, the state says which).
- **Honest limit.** Secret detection is pattern-based; leave capture off where plans may name credentials. Only new
  plan calls are captured. The divergence findings stay counts-only whatever this setting is.

Details that matter when you read the data:

- Secrets are always redacted one way and look like `[REDACTED_SECRET_n]`. PII is redacted, or tokenized into the vault
  (tokens look like `EMAIL_<12 hex>`) when the PII vault is on, `CC_ENCRYPTION_KEY` is set and a database is present. A row containing any secret is never restorable.
- All content tokens share one vault scope, `cc_content`. Tokens are deterministic, so the same email links across rows.
- Debug-log line lengths are measured after redaction.
- `/__cc_status` on the proxy has `content_recording` (what content storage does; its `content_protection` is a hint,
  since at run time the proxy can fall back to redacted) and `tool_decisions.recording` (whether tool decisions are
  being recorded). They mean different things.

## Delete the old debug log

Before this change the proxy wrote every prompt, message and tool result, unredacted apart from credential-shaped
strings, to `demo/cc_proxy_debug.log` (several GB on the machine where this was found; it keeps growing while an old proxy build writes it). Code never
deletes, truncates or writes to that file; you must remove it. Stop the proxy first (an old build keeps writing it, and
Windows keeps the file open while the proxy runs), then:

```powershell
Remove-Item C:\contextcompiler\demo\cc_proxy_debug.log
```

or in Git Bash / a POSIX shell, from the repository root:

```bash
rm demo/cc_proxy_debug.log
```

If that file was ever copied, backed up or shared, treat any credential that appeared in a prompt or tool output as
exposed and rotate it.

## Redact rows stored before this change

Rows written to `cc_content` before this change hold raw text (they have no protection label, so the dashboard treats
them as legacy). The dashboard shows them redacted. This rewrites them in place, for good:

```bash
cc-dashboard --redact-legacy-content
```

It works in batches of 500. If it fails part-way it keeps the finished batches, leaves the rest unchanged and exits 2;
run it again to resume. It refuses to run against a read-only dashboard (`CC_DASHBOARD_READ_ONLY=1`).

## Restoring an original

Only rows stored as vault tokens can be restored, only by an admin, only with a written reason (kept in the audit log,
at most 400 characters), and only when the dashboard has the same `CC_ENCRYPTION_KEY` the proxy used:
`POST /api/content/{packet_id}/restore` with `{"reason": "..."}`. Status codes: 400 missing reason, invalid JSON, or reason longer than 400 characters; 403 not an admin; 404 row
not stored; 409 not restorable (redacted row, secret redacted, no key, or a read-only dashboard); 413 body larger than
4 KB; 415 Content-Type is not JSON; 503 audit log unavailable or no database. A restore with unresolved tokens returns
200 with `complete: false`, leaves the unresolved tokens in place as placeholders, and records their count in the audit
log. The Compliance page shows per row the protection and whether restore is possible and why not; "Verify All"
really decrypts every token, but only of the newest 500 restorable rows.

Vault entries are not re-encrypted when you rotate `CC_ENCRYPTION_KEY`; entries made under the old key fail to restore
(`decrypt_failed`).

## Backup and restore

A shared install has two things worth protecting: the Postgres database (every run, namespace, workspace, grant,
token hash, guard event and budget counter) and a handful of local key files under `~/.context-compiler` (or
`$CC_STATE_DIR`): `vault.key` (the PII vault — without it, PII tokenized in old replies cannot be restored),
`handoff.key` (governed handoffs — without it, packages this install sealed cannot be verified), `telemetry.key`
(the OpenTelemetry pseudonym key), `attach.key` (the attachment registry) and `dashboard-secret.key` (dashboard
session signing — losing it signs out every active session, nothing more). In local mode, `dashboard-users.json`
(the account store, with the password hashes) lives there too in **both** modes: Postgres holds the mirrored
principals (identity, status, grants) but never a password, so a shared install signs in from this file and must keep it
on one volume for all dashboard replicas (back it up like the key files). None of these files are secrets a provider ever sees — losing one does not expose anything to a third
party, it only makes data your own database already holds (or a session someone is already in) unreadable or
unusable going forward.

`scripts/backup_restore.py` does both halves in one step:

```bash
python scripts/backup_restore.py backup --dsn postgresql://user:pw@host:5432/ccdb --out /path/to/backup-2026-10-19
python scripts/backup_restore.py restore --dsn postgresql://user:pw@host:5432/ccdb --in /path/to/backup-2026-10-19
```

`backup` runs `pg_dump -Fc` (pg_restore's custom format: compressed, restorable into a different server or a newer
Postgres within the same major version) and copies whichever key files exist into the backup directory, next to a
manifest naming them (never the files' contents, and never a password — the manifest records only the DSN's
hostname). `restore` refuses a database that already has tables, and refuses to overwrite an existing key file,
unless you pass `--force`; a forced overwrite keeps the file that was there as `<path>.bak`, so a restore run by
mistake is itself undoable once. Neither command creates or drops a database itself — name an existing, empty one
to restore into.

`scripts/dr_drill.py` proves the pair works (backup a scratch database, restore into a second, compare tables, columns, row counts, a canary and the key files, print PASS or FAIL), and `CC_PG_DOCKER_CONTAINER=<name>` runs the Postgres client tools inside a container for a host without them. The container layout, upgrade and rollback are in [deployment/customer-guide.md](deployment/customer-guide.md).

Not covered: `cc.config.json` (install configuration, not a secret — back it up with your other config files) and
provider API keys (never stored by this script; keep those in your environment or secrets manager as you already
do). Tested in `python/tests/test_backup_restore.py` (a full round trip against a scratch Postgres database, plus
the two refusal/`--force` paths) — not yet exercised against a different Postgres *version* than the one it was
dumped from, which the custom format supports in principle but this install has not verified across a version
boundary.

## Compile checkpoint

The proxy keeps a small record of how it compressed each item, so a restart does not change the bytes it sends and
the provider's prompt cache survives ([cache-recovery.md](cache-recovery.md)). What it holds and what it does not:

- **No content at rest.** No prompt text, tool output, model output, ciphertext, or unkeyed hash of any text. It holds
  keyed digests (BLAKE3 in keyed mode, truncated to 128 bits), a compression level 0 to 3, kept sentence positions,
  keyed scope ids, a compiler fingerprint, timestamps, and the last call's model id and 1-hour-cache flag. Test:
  `test_checkpoint_no_content.py` scans the stored bytes (raw, hex and base64) for marker strings and for their
  unkeyed SHA-256, BLAKE3 and BLAKE2b digests, and finds none.
- **Keyed digests.** Without `CC_CHECKPOINT_KEY` (or the local key file) a digest cannot be tested against a guessed
  text, and a stored value cannot be linked across conversations or workspaces (each digest includes its scope).
  Treat the key like the vault key. In shared mode set it on every replica (the same value, with the same
  `CC_VAULT_KEY`); a missing key turns the checkpoint off (`no_key`); rotating it costs one re-cache.
- **Tamper outcome.** The checkpoint selects parameters only. Every restored decision is verified against a keyed digest
  of the bytes it produced, bound to the conversation and workspace. A forged, flipped, copied, truncated or stale
  entry is a cache miss (counted as `pins_mismatched`, `records_corrupt` or a load error), never a wrong prefix and
  never another workspace's content. Local file records carry a MAC; a file with a bad header is moved aside as
  `*.corrupt-<time>` and the proxy starts empty. A database writer without the key can only cause misses.
- **Access.** The local directory is owner-only (0700; files 0600; a user-only ACL on Windows, checked after it is
  set; the store refuses to open otherwise). The shared tables are in the proxy's own database, carry the workspace and
  organization ids, and are deleted with the workspace. They have **no row-level security policy yet**: that and
  keying the trace rows' conversation key are part of the scale-out isolation work. Until then, give the proxy's
  database role only to the proxy.
- **Reuse is per workspace.** The proxy's result cache is keyed by workspace and conversation in shared mode; two
  workspaces sending the same text share neither results nor hit timing.

## Row-level isolation (17 workspace-scoped tables)

A second, independent layer under the application-level workspace/namespace scoping everywhere else: Postgres Row-
Level Security on every table whose workspace link is reliable (directly, via `cc_run_workspaces`, via
`cc_spans.run_id`, or via `cc_projects.workspace_id`), enforced even against the connecting database user (`FORCE ROW LEVEL SECURITY`), not just
other roles. It is purely additive — a session that never calls into it (every script, test, demo, the proxy's own
writer, a local-mode install, an org-wide admin view) behaves exactly as before; only the dashboard's own
per-request connections set a session-level scope, to the principal's actually-visible workspace ids. The point is
a backstop: a dashboard route that forgets its own `WHERE` clause still shows nothing outside that scope. A few
tables are intentionally left out (hash-keyed content shared across workspaces by design, org-wide settings, one
table with no reliable linkage) — named in full, with the reasoning, in
[trust-boundaries.md, "Proxy → Database"](trust-boundaries.md#3-proxy--database), along with the exact SQL; the
mechanism itself is `python/context_compiler/rls.py`, proven against a real non-superuser Postgres role, once per
table, in [`test_rls_pg.py`](../python/tests/test_rls_pg.py). The MCP gateway adds `cc_mcp_sessions` (workspace-scoped) and
`cc_mcp_servers` / `cc_mcp_snapshots` (org-scoped: visible only when the row's organization is a scoped workspace's);
these three are in addition to the 17. The embedded SDK adds `cc_workspace_runtime`, `cc_budget_leases`, `cc_runtime_hosts` and `cc_runtime_charges` (workspace-scoped) and `cc_runtime_batches` (scoped through its host). The gateway integration adds `cc_gateway_workspace_keys` (workspace-scoped) and `cc_gateways`,
`cc_gateway_keys`, `cc_request_gateways`, `cc_gateway_costs` and `cc_gateway_reconciliations` (org-scoped). The A2A gateway adds `cc_a2a_tasks`, `cc_a2a_contexts`, `cc_a2a_tickets` and `cc_a2a_push_configs` (workspace-scoped)
and `cc_a2a_agents` / `cc_a2a_cards` (org-scoped through the agent's asset).

## Identity (SSO, SCIM, service principals)

Setup is in [identity.md](identity.md); this is what it means for the security model (shared installs only).

- **MFA, SAML, workload identity (identity hardening).** Local password sign-in supports TOTP with single-use recovery codes (review finding F-12; secrets sealed with AES-256-GCM, failures counted in the sign-in limiter), an installation policy can require it, and `require_mfa_claim` makes the dashboard check that an OIDC/SAML identity provider asserted MFA. SAML 2.0 assertions are validated in Rust (pinned RSA certificate, signature-wrapping defences, replay cache). Cloud workloads obtain workspace tokens from a presigned AWS STS request (regional endpoints only) or a cloud OIDC token, mapped by an admin. See [identity.md](identity.md#mfa-for-password-sign-in-local-accounts).

- **Secrets handling.** The SCIM token, service-principal secrets and device codes are stored as SHA-256 hashes and
  compared in Rust in constant time; each plaintext is shown once. The OIDC client secret is never stored: settings
  hold a reference, `env:CC_OIDC_<NAME>` or `file:<path>` inside `CC_OIDC_SECRETS_DIR` (symlinks resolved), so an org
  admin cannot make the server read an arbitrary environment variable or file. ID tokens, access tokens, client
  secrets, SCIM tokens, device codes and exchange codes are never logged or audited.
- **Model-connection and judge credentials follow the same rule.** A model connection's credential and the evaluation
  judge's key variable are references the server later resolves and sends (as `Authorization: Bearer`, `x-api-key` or
  `api-key`) to an endpoint the same administrator configures, so what a reference may name is restricted, in Rust
  (`cc_safety::secret_ref`, one function for both):
  - `env:CC_MODEL_SECRET_<NAME>` (NAME: 1 to 64 of `A-Z 0-9 _`). For the judge, the setting holds the bare variable
    name and the same rule applies.
  - `env:<NAME>` for a name the operator listed in `CC_MODEL_ENV_ALLOW` (comma-separated, set where the dashboard and
    proxy processes start, not editable in the dashboard), for example `CC_MODEL_ENV_ALLOW=ANTHROPIC_API_KEY`. A
    listed name beginning with `CC_` is ignored, so `CC_SECRET_KEY`, `CC_ENCRYPTION_KEY`, `CC_VAULT_KEY`,
    `CC_METRICS_DSN` and every other install variable can never be named.
  - `file:<path>` inside `CC_MODEL_SECRETS_DIR` (symlinks resolved, `..` refused, a relative path is taken from that
    directory). With the variable unset no `file:` reference is accepted.

  Anything else is refused with the fixed code `credential_reference_not_allowed`: when a connection or the judge
  setting is saved, and again every time a stored reference is read, so a refused reference reads nothing and no
  request is sent. The refusal never contains a value.

  **Upgrading.** Earlier versions accepted any `env:NAME` and any absolute `file:` path. Stored connections that hold
  such a reference stay listed, show `credential_error: credential_reference_not_allowed` and "does not resolve", and
  their Test, Discover and judge use fail with that code until fixed; any edit of such a connection must also correct
  the credential. The default judge key variable `ANTHROPIC_API_KEY` is refused the same way (content judging falls
  back to `metadata` and names the reason) until the operator acts. To fix, either list the existing variable names
  (`CC_MODEL_ENV_ALLOW=ANTHROPIC_API_KEY,OPENAI_API_KEY`), or rename the variables to `CC_MODEL_SECRET_<NAME>` and
  update each connection's credential (and `CC_EVAL_JUDGE_KEY_ENV` or the judge key setting) to match; move key files
  into one directory, set `CC_MODEL_SECRETS_DIR` to it and change the references to `file:<name>`. Then restart the
  dashboard and proxy. A judge key variable that only the operator can set is operator-trusted and is not restricted:
  the command line (`agentqila eval --judge-key-env`), the process environment (`CC_EVAL_JUDGE_KEY_ENV` of
  application evaluation) and the proxy's own configuration file (`readiness_judge.api_key_env`). Every name that can
  arrive from the dashboard, an API call or a stored record (the Settings judge key, a model connection bound to the
  judge role) is held to the rule inside the judge itself, and a bound connection whose stored reference is refused
  never falls back to the Settings key. The evaluation page reports a refused key as `credential_reference_not_allowed`,
  distinct from a variable that is allowed but not set. The same Rust rule now also decides the OIDC, MCP, A2A and
  gateway references (each keeps its own variable prefix and secrets-directory variable).
- **Model-connection Test and Discover use the outbound URL guard** (`outbound_url.py`, the guard webhooks, connectors
  and SSO use): the address is validated before the call and again at connect time (pinned: every DNS answer is
  judged, the call goes to the answer that was checked), redirects are not followed, environment proxies are not used,
  link-local, unspecified, multicast and metadata addresses are never called, and on a shared install
  (`CC_INSTALL_MODE=shared`) a loopback or private endpoint is not called (the result is `endpoint_refused`). The real
  model calls (`models_store.http_call`) and the judge call of a bound connection follow the same rule, so a connection
  that Tests also works, and one that is refused is refused everywhere.
- **Private model endpoints on a shared install (`CC_MODEL_ENDPOINT_ALLOW`).** The operator, in the environment of the
  dashboard and proxy processes (never a dashboard setting, never part of a connection), lists what model connections
  may reach: comma-separated addresses (`10.0.0.5`, `::1`), CIDR ranges (`10.20.0.0/16`, `fd12:3456::/32`) and exact
  host names (`ollama.internal`, `localhost`; no wildcard, no suffix, no port). A name that is not listed is allowed
  only when every address it resolves to is public or inside a listed range; a listed name is allowed whatever it
  resolves to. The decision is made in Rust (`cc_models::endpoint`) beside the guard's rules and only widens the
  shared-mode part: link-local, unspecified, multicast, metadata names and the numeric spellings the guard refuses
  (`127.1`, `2130706433`) stay refused even inside a listed range, redirects are still not followed, and DNS pinning
  still applies. An entry that does not parse is dropped (nothing is guessed). Unset: nothing changes. On a local
  install the guard already allows loopback and private model servers.
- **Sign-in.** Authorization code with PKCE (S256), `state` and `nonce`; the ID token is verified in Rust (RS256,
  issuer, audience, expiry, `nonce`). A person is keyed by the provider's `oid`/`sub`, never by name or email. The
  dashboard session reaches the browser through a single-use, 60-second exchange code that redeems only in the browser
  that finished the sign-in (a SameSite=Strict cookie bound to it), JSON only, same origin.
- **Break-glass.** SSO cannot be enabled without an active-admin break-glass account, and the last one cannot be
  removed, disabled, demoted or deleted while SSO is on (409 `last_break_glass`, 400 `no_break_glass`). With SSO on,
  password sign-in is refused for every other user with the same answer as a wrong password.
- **Fail-closed list.** Refused rather than admitted: no database or a read-only dashboard; an identity table that
  cannot be read (password sign-in answers 503); an unreadable client secret; any failed ID-token check; a SCIM or
  OAuth credential that does not match; a disabled principal or a non-member asking for a workspace token; a
  workspace token the proxy's gate would refuse (never issued); an http issuer off loopback; an http dashboard or proxy
  URL in `agentqila login` off loopback.
- **Refusal codes** are fixed strings with no driver text; the table is in [identity.md](identity.md#security-summary).
- **Rate limits** are per client address (the TCP peer; the dashboard does not trust `X-Forwarded-For`): failed SCIM
  bearer attempts, failed `/oauth/token` client authentications, `/oauth/device` starts (20 a minute) and refused
  user-code approvals (per user). A valid credential is always accepted. Behind one reverse-proxy address an
  organization shares the limits.
- **Audit** rows are written after the change commits and never raise; if the audit insert fails, the change stands.
- **Limits.** Exchange codes live in one dashboard process (run a single process). Behind a TLS-terminating proxy the
  dashboard cannot see the public scheme (it ignores forwarded headers), so terminate TLS on the dashboard or let the
  proxy pass the connection through with `Host` preserved; otherwise the SSO exchange's Origin check fails.

## Connectors (Databricks Unity Catalog mirror)

Setup and behaviour are in [connectors.md](connectors.md); this is what it means for the security model (shared
installs only; in local mode the routes answer 404).

- **Read-only toward Databricks.** The connector issues GET requests to the SCIM and Unity Catalog REST APIs plus the
  OAuth token POST. It runs no SQL, reads no table data and never writes to Databricks. Redirects are not followed
  (the bearer token would go wherever they point), each call has a 10 second total timeout and a response size cap.
- **Never wider than Databricks.** Grant translation runs in Rust and maps only known privileges, matched exactly:
  `SELECT`, `READ VOLUME`, `EXECUTE` and `ALL PRIVILEGES` become `read` on leaf securables and only for a principal
  that also holds `USE CATALOG` and `USE SCHEMA`; owner, `MANAGE` and `BROWSE` become `browse`. It never produces
  `manage` or `content`. Anything unknown gives nothing.
- **What is enforced.** The mirror's schema-level `browse` grants show a schema and its metadata. Each per-object
  `read` grant is an asset-scoped grant (cc-catalog contract 5), decided in Rust on that one asset
  (`asset_decide`): inside a workspace the catalog is bound to, it opens that object's page, its row in the schema's
  asset list and its search hit, and shows the schema and catalog by name only (`browse`). Every structural check
  of a schema decision still applies (workspace member, catalog bound, archived workspace, the role ceiling and a
  `read_only` binding cap), every link of a delegation chain must hold it, and it never widens a schema, catalog or
  organization decision: no sibling asset, no runs or spend. An org admin's view is unchanged. A hand grant on a
  mirrored asset is refused (`connector_owned`). AQ serves metadata only, never table data.
- **Not LLM tools.** Mirrored Unity Catalog functions are `dataset` assets (label `uc:function`), never tool
  registrations: the tool registry skips every connector-owned asset, so a mirror never changes tool filtering.
- **Fail closed.** Any HTTP error, timeout, redirect, malformed answer, exceeded budget or core failure writes nothing:
  the last mirror stays and the connector is marked `stale` (or `error` for a rejected client or an unresolvable
  secret). A failed sync changes no access. A securable AQ cannot hold is left out, which can only hide access.
- **Secrets.** The Databricks client secret is a reference, `env:CC_DBX_<NAME>` or `file:<path>` inside
  `CC_CONNECTOR_SECRETS_DIR` (symlinks resolved), so an org admin cannot make the server read an arbitrary environment
  variable or file. A request carrying a secret value is refused (`400`). The secret and access tokens are never
  stored, logged, returned, audited or put in an exception; the token cache is in memory only. Audit rows hold the
  actor, action, connector id and field names.
- **Matching rules.** A Databricks principal matches a AQ principal only by identity-provider object id (SCIM
  `externalId`), never by name or e-mail; only a AQ principal whose `source` is the configured identity provider can
  match; the kind must agree and the AQ principal must be active. Inactive Databricks users and service principals,
  principals without an `externalId`, and ids claimed twice on either side are left unmatched and listed, never
  guessed.
- **Owned rows.** A connector catalog, and its namespaces, assets, grants, run assignments and budgets, refuse hand
  edits (409 `connector_owned`); a sync replaces exactly the connector's rows. A delete waits for a running sync (409
  `busy`). Workspace bindings stay manual, so a catalog reaches a workspace only when an org admin binds it. Labels
  never restrict access.
- **Isolation is additive, not exclusive.** The mirror only adds grants; it does not take away access AQ gives by
  other means. Org admins, and anyone holding a hand grant on `org_default`, see every connector catalog's metadata
  regardless of Databricks. Org-level grants are the org admin's choice and are not refused.
- **Hosts.** An org admin can point a connector at any `https://` host, but it only ever sends the secret an operator
  provisioned as a reference. Operators who want connectors pinned to Databricks set `CC_CONNECTOR_ALLOWED_HOSTS`
  (comma-separated suffixes starting with `.`); unset, any https host is accepted.
- **Access.** Every connector route is an org-admin route.

## MCP gateway (shared mode)

Setup, client configuration and limits are in [mcp-gateway.md](mcp-gateway.md); this is what it means for the
security model (shared installs only; in local mode every `/mcp` request answers 404).

- **Same grants as LLM tool calls.** The proxy route `/mcp/<workspace>/<server>` requires a AQ token (a workspace token
  or a service principal's access token) whose workspace is the path's (`403 workspace_mismatch` otherwise). A tool is
  decided as `mcp__<server>__<tool>` by the same Rust decision as the tool filter, with the caller's chain. A tool that
  is not allowed is absent from lists and refused on a call before anything is sent upstream; a call also needs the tool
  in the approved snapshot.
- **The AQ token and every other caller header stop at the proxy.** Upstream requests carry only `Content-Type`,
  `Accept`, `MCP-Protocol-Version`, `Last-Event-ID`, the upstream session id and the server's credential. A browser
  `Origin` is refused unless listed in `CC_MCP_ALLOWED_ORIGINS`.
- **Upstream credentials are references.** `env:CC_MCP_SECRET_<NAME>` or `file:` inside `CC_MCP_SECRETS_DIR`; the
  fixed prefix means a reference can never name another setting. Only org admins create, edit or delete a row. The value
  is never stored, returned, logged or put in a record.
- **Where it connects.** `https://` only (loopback only with `CC_MCP_ALLOW_LOOPBACK_HTTP=1`, tests and demo). Servers on
  an internal network (private, shared 100.64/10, IPv6 unique-local, link-local, loopback) are unsupported: refused at
  registration, and every resolved address is checked again at connect, which connects to the checked address.
  Redirects are never followed. `CC_MCP_ALLOWED_HOSTS` pins host suffixes.
- **Rug-pull defence.** A digest over every tool and prompt definition and the server's instructions is approved by an
  org admin; any other digest quarantines the server on every replica. Servers are `pending` until the first approval.
  Detection is bounded by `probe_ttl_s` (default 60 s; at once on a `list_changed` notification that reaches the
  replica), so a silent change can go unnoticed for up to that long.
- **Approval is org-admin only today.** The route also accepts a holder of `manage` on the server's asset, but the role
  ceiling caps every grant at the caller's role and only `admin` reaches `manage`.
- **A server cannot reach the client.** The client's `sampling`, `elicitation` and `roots` capabilities are removed and
  every server-to-client request is dropped. Resources and prompts are available only when the whole server is allowed.
- **Sessions** are 32 random bytes held by the client; only their SHA-256 is stored, bound to server, workspace,
  principal and credential. The upstream session id never reaches the client.
- **Content-free records.** `cc_tool_access_decisions` rows with the phases `mcp_list` (withheld) and `mcp_call`
  (refused) hold ids, the key and codes: never arguments, results, definitions, URLs or session ids. A row links to a run
  only when the run header names a run that belongs to the caller's workspace. The tables `cc_mcp_servers` and
  `cc_mcp_snapshots` hold an endpoint, a credential *reference* and tool definitions as the server published them
  (definitions, not model content).
- **Limits.** Streamable HTTP only (no stdio, no batches). Probe failures are answered `upstream_unavailable`. A client
  that hangs up, or a stream past `CC_MCP_MAX_STREAM_S` (default 3600 s), frees its slot. Schema numbers beyond 64-bit
  float precision are hashed as floats. On a multi-organization install the Account routes are install-wide today.
- **One trust domain per install.** On a multi-organization install any org admin could edit, delete or approve any
  gateway row, point a row at any `env:CC_MCP_SECRET_*` reference, and an exact `mcp__<server>__<tool>` tool asset opens
  that server's tool. Not reachable today (single organization); carried to the multi-organization work.
- **Reads and sessions.** In shared mode the LLM tool policy also reads `cc_mcp_servers`; a failed read answers
  `503 tool_policy_unavailable`. A session closed on one replica stays usable on another for up to 30 s (same
  principal and credential).

## A2A gateway (shared mode)

Setup, client configuration, delegation, push and limits are in [a2a-gateway.md](a2a-gateway.md); this is what it
means for the security model (shared installs only; in local mode every `/a2a` and `/a2a-push` request answers 404).

- **Same grants as tools, for every link.** The route `/a2a/<workspace>/<agent>` takes the same AQ credentials as LLM
  calls, and the token's workspace must be the path's. Every link of the caller's chain needs `read` on the agent's
  asset in a bound workspace (`cc-catalog` contract 7 `agent_decide`). The agent must be approved. Depth is capped per
  agent (default 3 agent links, at most 8 links in all), and an agent already in the chain is refused. A refusal is
  answered before anything is sent upstream.
- **No unsigned identity.** The chain comes only from AQ credentials and CC-issued delegation tickets. A ticket is
  stored as SHA-256, bound to its audience agent's own credential and to the workspace, and ends with its task. On a
  withdrawal its whole chain is re-decided. Every `X-CC-*` header, and any header carrying `ccwt_` or `cca2a_`, is
  stripped from what the proxy forwards, as is every metadata key under `https://contextcompiler.dev/`.
- **Credentials stop at the proxy.** Upstream requests carry only `Content-Type`, `Accept`, `A2A-Version`, the
  intersected `A2A-Extensions`, the agent's credential (a reference: `env:CC_A2A_SECRET_<NAME>` or `file:` inside
  `CC_A2A_SECRETS_DIR`) and, for `cc_jwt` agents, AQ's signed assertion (EdDSA, at most 60 s, pairwise subject ids by
  default). A browser `Origin` is refused unless listed in `CC_A2A_ALLOWED_ORIGINS`.
- **Where it connects.** As the MCP gateway: `https://` on public addresses, re-checked at connect, no redirects;
  `CC_A2A_ALLOWED_HOSTS` pins host suffixes; loopback only with `CC_A2A_ALLOW_LOOPBACK_HTTP=1`.
- **Rug-pull defence.** The approved card digest (JCS over the card and extended card) is the trust anchor. Any other
  digest quarantines the agent on every replica, within `probe_ttl_s` (default 60 s). Callers get a card republished
  with the gateway as the only interface, signed with `CC_A2A_SIGNING_KEY`. Upstream card signatures are not
  verified.
- **Ids are the gateway's.** Task and context ids are minted by the gateway and bound to the caller. Another caller's
  id is answered as a missing one, and the upstream's ids never reach callers.
- **Content in both directions.**
  - Caller parts pass the secret guard (`block`) and the guardrail presets.
  - Binary parts need `allow_binary_parts`, and `url` parts are refused.
  - Sealed handoff packages are imported by the governor, with replay checked in the shared single-use store; a
    package for an agent without `read` on its namespace is blocked.
  - Answers, stream chunks and push payloads pass the reply secret guard and moderation.
- **Push cannot reach the internal network.** It is off until `CC_A2A_PUBLIC_URL`, `CC_A2A_PUSH_ALLOWED_HOSTS` and the
  vault key are set. The remote agent gets only AQ's URL and token. The caller's credential is sealed with the vault
  key. Every delivery re-decides the stored chain and connects only to a pinned public address, with no redirects.
- **Content-free records.** `cc_tool_access_decisions` phases `a2a_card` and `a2a_call`, and ids-only `cc_a2a_tasks`
  rows. `cc_a2a_cards` holds cards as agents published them, and `cc_a2a_push_configs` holds the caller's webhook URL
  and the sealed credential.
- **Limits.** The accepted limits are listed in [a2a-gateway.md](a2a-gateway.md#limits): a secret split across two
  push webhooks, the in-memory push queue, budget accounting of refused messages, and re-enable dropping the approval.
  The A2A keys are not yet in the replicas' key-fingerprint check. The gateway is one trust domain per install.

## Gateways: Portkey and LiteLLM (shared mode)

Setup, the two directions, the modes and every limit are in [gateways.md](gateways.md); this is what they mean for the
security model (shared installs only; in local mode nothing is built and `CC_UPSTREAM` pointing at a gateway stays a
plain pass-through).

- **Nothing of AQ's reaches an outbound gateway.** AQ tokens, the project, conversation, scope, user-token, assertion and
  hop headers, and AQ's own provider keys (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`) are never sent. If `CC_UPSTREAM` equals
  a registered gateway's address and no outbound profile applies, requests are refused `503 gateway_not_configured`
  instead of being sent with AQ's provider keys. The one AQ header that can cross is the relay hop marker, signed with the
  hop key, only to a gateway that is also registered inbound.
- **Managed or client credentials.** In `managed` mode every client credential header either gateway authenticates from
  is removed (LiteLLM: `Authorization`, `x-api-key`, `x-litellm-api-key`, `api-key`, `x-goog-api-key`,
  `Ocp-Apim-Subscription-Key` and the configured key header; Portkey: `x-portkey-api-key`, `x-portkey-virtual-key`) and the
  organization's key, a reference to a secret, is injected; the gateway's key-spend, limit and cost reply headers are not
  shown to the client. In `client` mode the client's own gateway credentials pass, a AQ token in them is refused
  `invalid_credential`, and the AQ token travels in `X-CC-Token`. **A request no AQ token identified is refused
  `gateway_identity_required` on a managed gateway** (the organization's key is never spent on it).
- **Inbound: a gateway key is not a person.** A `gateway_key` is a token of the gateway's service principal: 1 to 90 days,
  at most 2 live per gateway, issued once and shown once, revoked on a principal change or delete, and usable only
  through the gateway's inbound policy and, if set, its source networks (the socket address, never `X-Forwarded-For`).
  Access is always the intersection of the person and the gateway (chain `[person, gateway]`).
- **Three inbound trust modes.** `gateway_only` trusts the gateway entirely; `user_token` needs the person's own AQ token end
  to end and trusts the gateway for nothing but delivery; `asserted` (LiteLLM only) trusts whoever controls the gateway's
  signing hook and secret. **There is no unsigned user header**: a bare user header is never read, and an assertion is an
  HMAC bound to the gateway, the workspace and a 60 s window. Anything ambiguous (both headers, a repeat in any case, a user
  token or assertion with a credential that is not a gateway key or in the wrong mode) is refused with a fixed code and the
  request goes nowhere.
- **Replay.** An assertion nonce is single-use **per replica** for 120 s (up to 100,000; a full store refuses requests, it
  never evicts); a replay on another replica inside the 60 s window is possible and acts as the same person through the same
  gateway, whose key the replayer must also hold. A relay's hop marker is single-use per replica as well, so a copied marker
  can be honoured on up to replicas − 1 further replicas; any marker that is missing, forged, stale, reused or unstorable is
  charged (over-count, never under-count).
- **The LiteLLM hook is verified against the repository's fake of LiteLLM only**, not a real one.
- **Charged once.** A relay (AQ → gateway → AQ) is charged by the outer hop; gateway-reported costs are stored only for
  reconciliation and never enter a budget, the ledger or a page total. AQ budgets and gateway budgets are independent.
  When a gateway falls back to another model, AQ charges the model the client asked for (never under-charges).
- **Log pulls.** Credentials are references (`env:CC_GW_SECRET_<NAME>`, `file:` inside `CC_GATEWAY_SECRETS_DIR`); `https`
  only (loopback with `CC_GATEWAY_ALLOW_LOOPBACK_HTTP=1`, tests and demo), `CC_GATEWAY_ALLOWED_HOSTS` pins host suffixes
  and must include a Portkey export's download host, every resolved address is checked again at connect, redirects are never
  followed, a response is capped at 64 MiB. **Shared installs should set `CC_GATEWAY_ALLOWED_HOSTS`**: unset, any public
  host passes, so an Account admin can point a gateway's `admin_url` at a host they choose and have AQ send it the log
  credential (`log_credential_ref`'s secret) on the next pull; pinned, both the `admin_url` and the log credential only
  ever go to the gateway hosts you listed. Only ids, model, token counts, cost, currency, cache flag and timestamps are
  kept from a row; prompts, responses and other metadata are dropped before storage. Portkey leaves the exports it created
  in its account (counting exports stay as drafts).
- **One trust domain per install.** The Account routes are install-wide today (any org admin sees and edits every
  organization's gateways, keys and reconciliation runs); a gateway is created in an organization and the outbound gateway is
  `org_default`'s. Not reachable on a single-organization install; carried to the multi-organization work.

## Embedded SDK (shared mode)

An application can run the proxy's request-path decisions in its own process (guide: [embedded-sdk.md](embedded-sdk.md);
shared installs only, in local mode nothing is built). This is what it means for the security model.

- **The application holds its own provider key, so it is not a proxy.** It can call the provider without the SDK, patch
  the SDK, change its local verdicts, under-report its own usage and drop its own telemetry. It cannot get another
  principal's or workspace's policy, names or ids, act as another principal, write records or spend into another
  workspace, raise or unblock a budget (the ledger and limits are server-side), use the MCP gateway or assets beyond its
  grants, keep a revoked token working beyond the bound below, or extend a bundle or lease. **To enforce rules against the
  application's owner, use the proxy and do not give the application a provider key.** The control plane cannot attest
  that a host runs an unmodified SDK.
- **Off by default, per workspace.** An org admin sets a workspace `proxy_or_embedded`; the default `proxy_only` makes the
  policy route answer `403 embedded_not_permitted` and the SDK refuse every call. The setting, the bundle lifetime (30 to
  300 s) and the largest lease are audited (`runtime.set`) and move the auth epoch.
- **Identity is the control plane's.** The routes (`/api/runtime/*`, permission class `runtime`, scope `workspace`) take a
  workspace token through the same resolver as the proxy: no credential, a bad, expired or revoked token, an ambiguous
  credential and a gateway key are refused with the proxy's codes and counted. A person's token is presented again as
  `X-CC-User-Token` for `acting_as`; the application's principal must be a member of the person's workspace. A caller can
  never name its workspace: it is the token's (or the person's), and `?workspace=` naming another is `403`. Only
  `GET /api/runtime/keys` takes no credential (public keys; 60 per minute per address). Limits per minute: policy 60
  and epoch 20 per credential and host (`X-CC-Host`, else the client address) under a per-credential ceiling of 6,000
  and 2,000 (100 hosts at their full rate), lease 600 and records 600 per credential; `429` with `Retry-After`. Principal
  ids are user names: an email's or UPN's `@` is kept.
- **A bundle is signed and bound.** Ed25519, `kid`, `iss` (`CC_RUNTIME_ISSUER`; set it, the default is `inst_default`),
  an audience that is exactly the presented token id(s) (a bundle for one credential, or a runtime-only bundle used under
  `acting_as`, is refused), a monotonic expiry from the fetch, and an epoch the host must not go back past. It holds only
  the principal's facts, with tool names as workspace-salted digests; other workspaces' names, ids, rules and grants,
  secrets and references are never written. The signing key is a 32-byte seed in `CC_RUNTIME_SIGNING_KEY`
  (`env:` / `file:` inside `CC_RUNTIME_SECRETS_DIR`, written owner-only by `agentqila runtime-key init`, never
  printed, never in a table). A missing, weak or unreadable key makes every route answer `503 runtime_not_configured`.
  Rotating the key list needs a dashboard restart.
- **Revocation and changes.** A host polls the epoch every 15 s (jittered down, never longer): a revoked token, a removed
  member, a placement turned off, a rule or budget or setting written are seen within about 15 s plus one fetch while the
  control plane is reachable; while it is not, a held bundle works until it expires (the lifetime above), then calls are
  refused `policy_unavailable`. Nothing is ever forwarded ungoverned.
- **Records are bound to the token.** `POST /api/runtime/records` checks every record against the facts the credentials
  proved: another workspace or principal, a field outside the allow-list, a content-shaped string and a project or run of
  another workspace are refused per record and counted; run and request ids are namespaced by workspace, so a host cannot
  append to another workspace's run. Prompts, replies, tool inputs and outputs are never uploaded **unless** content capture is on for the workspace
  (off by default; see below); vault values, headers, tokens, keys and cost figures are never uploaded; usage is token
  counts that the server prices.
- **Opt-in content capture.** A `content` record (the only free-text field of the upload) is accepted only when the control
  plane's own current settings say content storage is on (install floor, organization, workspace and client profile, strictest
  wins) and the privacy mode is not Sealed; otherwise it is refused `content_not_permitted` and counted, whatever the host's
  bundle said. The runtime redacts before upload (PII replaced, a text with a secret never captured); ingest re-scans
  (`content_unredacted`), re-redacts PII and bounds the text at 32 KiB; storage applies the privacy mode (redacted, or
  ciphertext; Sealed stores nothing). Never vault-tokenized, never restorable. Fails closed: an unreadable setting is off.
- **Budgets by lease.** A host holds a signed lease (10% of what remains, at most the workspace's cap, $2 by default, 60 s).
  Every active lease counts as spent in full for every proxy replica and every grant; an unsettled one is charged in full
  at expiry, a settlement within 24 h corrects it, later ones are refused `lease_settlement_late`. A lease is bound to the
  host it was granted to; a host settles it only once no call on it is open and its usage was accepted, and a batch the
  control plane refuses leaves its leases to expire (charged in full). Exhaustion is sticky only once the ledger reaches
  a blocking limit; a shortfall held only by other leases is a transient zero lease. After a placement flip the usage of
  calls already made is still accepted (and settlements), nothing else. A budgeted workspace with no valid lease is
  `budget_unavailable` whatever `cost_rules_fail` says. A proxy replica's book keeps the peak spend it has seen in the period, so a reservation later released can stay
  counted there: over-counting, never under-counting.
- **Configure the dashboard and the proxy alike.** A bundle is compiled by the dashboard from the proxy's settings it
  reads from its own environment (`CC_VAULT`, `CC_VAULT_KEY`, `CC_VAULT_TYPES`, `CC_MODERATION_FAIL`, `CC_PROXY_URL`).
  `CC_MODERATION=0` and `CC_PROXY_GUARD=0` cannot be expressed in a bundle (embedded then checks where such a proxy
  does not).
- **Secrets and PII follow the proxy's effective policy, never a looser one.** `on_secrets` of `pass` is `warn`, `redact`
  is `block`; PII redaction is off while the vault is on. A text over 16 MiB counts as a secret (embedded only). A body
  that is not a JSON object is refused `invalid_body`.
- **The disk cache** (off by default) holds signed bundles only, directory `0700`, files `0600`, a user-only ACL on
  Windows (a directory whose permissions cannot be restricted is not used); each is re-verified on load, cannot extend a
  bundle, and holds no token.
- **No double governance.** A client whose base URL is one of the install's proxy URLs is refused `embedded_behind_proxy`.
- **Provider token endpoints** (Anthropic `POST /v1/oauth/token` on `anthropic.com` or a subdomain, OpenAI
  `POST auth.openai.com/oauth/token`; https only, no query) pass through the adapters ungoverned; every other non-model
  path, and the same path on another host or over http, is refused.
- **Rule text is stored in NFC.** A guard rule is normalised to Unicode NFC when written (and again when a bundle is
  compiled), so one rule cannot stop bundles from being signed.
- **Salted digests leak a little**, install-wide: a bundle's tool digests reveal how many tools are registered and, to
  someone who guesses a name, whether it is registered anywhere. Names, asset ids and namespaces are never revealed.
- **Projects and acting-as.** Project decisions use the chain's origin (the person), as the proxy does, so the application's
  service principal can act in a person's personal project when acting for that person. Tools, budgets and workspace
  membership use the whole chain.

## Responses API (OpenAI)

`/v1/responses` is governed like chat: the request is scanned and vaulted, replies and streams are scanned and held back,
stored responses come back only through the reply guard, and a workspace can refuse provider-held history
(`server_history: refuse`) and provider-side storage (`store: no_store`). What it cannot see is state kept on OpenAI's side
(`previous_response_id`, `conversation`, stored prompts, the stored copy of a response; the provider also keeps any text
the reply guard withheld from your client). Built-in tools that OpenAI runs (web search, file search, code interpreter,
remote MCP) are controlled by grants before use and by the secret and injection checks after. Conversations writes are guarded
at every string position (scanned, or refused when the guard would change a metadata key). Details, refusal codes and every
accepted behaviour: [responses-api.md](responses-api.md). The new table `cc_response_chain` holds hashes and ids only
([data-map.md](data-map.md)).

## Framework middleware and the loopback relay

Guide: [framework-middleware.md](framework-middleware.md). The framework helpers (LangChain and LangGraph, OpenAI Agents
SDK, Claude Agent SDK, Vercel AI SDK, Strands) are the embedded SDK around a framework's own clients and tools, so
everything in "Embedded SDK" above applies: shared mode only, the application holds its own provider key, and **a
tampered application can remove the middleware**. The middleware is not enforcement against the application's owner;
the proxy is. What is new:

- **Tool executions are checked.** Just before a tool runs, the process asks the core for a verdict from the bundle held
  now (`direction: execute` records, content-free: tool key, outcome and reason code; never the tool's arguments or
  result). A verdict that cannot be computed means the tool does not run. A person who is lost between the model call and
  the tool check is refused `acting_required` instead of falling back to the application's principal (`require_acting` is
  set whenever a person was bound, and stays set). What an allowed tool then does is outside the middleware.
- **Framework thread ids never leave the process.** The conversation id is a keyed BLAKE3 digest, with a context
  distinct from every other use of the vault key (`context-compiler conversation-id v1`), computed in Rust. A thread id
  is often an email or a user id; only the digest is sent.
- **The loopback relay (Claude Agent SDK only)** is the one new network surface. The Claude Code CLI runs as a
  subprocess and sends model requests with the application's key, so the process starts a small HTTP server for it and
  points the CLI's `ANTHROPIC_BASE_URL` at it. The server forwards each request through the same governed client as any
  `rt.wrap`ped client. Threat model:
  - *Who can reach it.* It binds `127.0.0.1` on an ephemeral port; the address is a constant (no option, setting or
    environment variable changes it). Any local process of any user on the machine can open a connection to that port,
    so reachability alone is not trusted.
  - *Capability.* The first path segment is 32 random bytes (base64url), compared in constant time. A wrong or missing
    capability is a 404 with an empty body, whatever else the request holds. The full URL is a secret held in the CLI's
    environment and the relay object; it is never logged, uploaded or written to a file. A process that can read the
    CLI's environment (same user, or root) can read it, but such a process can already read the application's provider
    key, so the relay adds nothing to what it can do.
  - *Browsers and DNS rebinding.* A request whose `Host` is not `127.0.0.1:<port>` or `localhost:<port>` is a 404 with an
    empty body, so a web page that rebinds a name to loopback gets nothing; the capability is a second, independent barrier.
  - *What it does with a request.* Only `POST /v1/messages` and `POST /v1/messages/count_tokens` (the query kept) are
    forwarded; every other path is refused `unsupported_path` in the Anthropic error shape, never sent upstream. A body
    over 32 MiB is 413 before it is read, more than 64 requests in flight are 503 `relay_busy` (counted only after the Host,
    capability and path checks, so a stranger cannot take the slots), a chunked request body is 411 and a content-encoded
    one 415. The upstream is the application's own Anthropic base URL; redirects are never followed (the `x-api-key` must
    not travel to another host) and upstream failures are `502 upstream_unreachable` with no detail. Hop-by-hop headers and
    every inbound `X-CC-*` header are dropped (only the runtime sets those); the CLI's own auth headers are forwarded to the
    upstream and never handed to the core or logged. A log line carries the method, the governed path, the status and the
    duration only.
  - *Fail closed.* An error before the reply starts is an error response, never a forward that skipped the runtime. A
    refusal reaches the CLI with the proxy's status and `x-should-retry: false`.
  - *Lifetime.* The relay lives with the session (`close()` waits up to 5 s for requests in flight; it is also closed
    at exit) and the server does not keep a Node process alive.
- **Detection, because prevention is incomplete.** The CLI can still be pointed around the relay by settings files on disk
  (`setting_sources`) or an `apiKeyHelper`. Attach refuses what the options can express (a base URL in `env`, inline
  `settings` with a provider switch or key helper, a custom transport or process spawner, an upstream that is the
  install's own proxy) and empties the Bedrock, Vertex, Foundry, Mantle and gateway switches in the CLI's environment.
  Files on disk are not read. After each turn the governed iterator compares the tokens the result reports with the tokens
  the relay governed and raises `ungoverned_calls_detected` on any excess. This detects a call that went around the relay
  and was large enough to show; it does not stop it, and it cannot attest the CLI.
- **Direct CLI connections.** Event logging, OAuth and policy checks go straight to `api.anthropic.com:443` and never
  touch the relay. They are not model calls and are not governed; the CLI is asked not to make them
  (`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`) unless the application overrides it.
- **Windows.** The relay's added latency was measured on Windows only; see the limits in
  [framework-middleware.md](framework-middleware.md#known-limits).

## Known limits

- Detection is pattern-based. AWS, OpenAI, Anthropic and Bearer keys glued to preceding word characters are not
  detected, and neither is a GitHub token followed by word characters.
- A vault token glued to word characters is neither restored nor reported as unresolved.
- The request vault covers the text the proxy walks: `system` (string or text blocks), message text, `tool_use` inputs
  and `tool_result` content (string or text blocks). Content that goes to the provider in clear: `document` blocks with
  a `text` or `content` source, `search_result` and `web_search_tool_result` blocks, `mcp_tool_use` input, and tool
  descriptions. Base64 image and PDF blocks are out of scope by design. Do not paste PII through those paths.
- The proxy's request vault tokenizes email, SSN and card numbers for Claude Code (all six PII types for other clients;
  `CC_VAULT_TYPES` changes it). Phone numbers and IPv4 addresses reach the model in clear for Claude Code. The model's
  thinking may show tokens (thinking blocks are signed and never changed); the reply text and tool inputs carry the
  real values. Only tokens minted from the current request are restored. Responses API replies are restored (see [responses-api.md](responses-api.md)).
- Content moderation (`cc_safety::moderation`, rules `builtin.moderation.<category>`, nine categories) defaults to
  warn for every category. Sexual content involving minors is a fixed floor: it always blocks and cannot be turned
  off, shadowed or lowered, also in plain-words child-safety tooling text. Self-harm warns and notifies the
  `moderation` channel; it never blocks or redacts. Redact and block act on resent history too; warn and notify
  count only new text. A floor match in resent history keeps blocking until the user removes the message (Esc twice,
  `/rewind`, or `/clear`).
- Moderation fails open: if the scan or the decision errors, the request is forwarded unmoderated and
  `/__cc_status` shows `moderation.degraded` with the error count and last error type. Two exceptions: a floor match
  already found by the scan is blocked even when the decision fails, and with `CC_MODERATION_FAIL=closed` any
  moderation error blocks the request and withholds a reply whose moderation failed. Shared deployments should set it. A lexicon file that fails to load is
  logged by error type and line number only, never the pattern.
- Moderation reads the user's text and tool results, the string values of tool_use inputs (the assistant's earlier
  ones in the history, and the reply's, streamed ones held until the block ends), and the reply text. It does not
  read the system prompt, thinking blocks, JSON keys, documents, search results or `mcp_tool_use` input.
- Moderation is a lexicon of phrasings: it misses paraphrase, misspelling and other languages, and a held-out
  paraphrase set scores 0 of 8. Treat it as a first line, not a classifier. What reaches the provider in clear is
  listed above. Moderation and restore do not cover replies in OpenAI shape.
- The Docker image's fix (see above, "Docker") is verified by replicating its build steps directly, not by an
  actual `docker build` + `docker run` in this environment; CI is what exercises the real image.
- Prompt scoring (opt-in) stores prompt text even with content storage off: see "What is stored".
- Workspace budgets: the proxy asks the provider for usage on an OpenAI chat stream that does not ask for it itself (`stream_options.include_usage`, in local mode too) and removes the usage-only chunk unless the client asked for it (a verified inbound gateway gets the chunk), so those streams are charged; batch
  results are not charged (the batch request itself is checked); a model with no price shows at $0 on the cost pages
  but is charged at the default price in budgets; spend reaches the other replicas within 1.8 s plus each replica's
  tick duration (2 s only on a fast database); a replica whose flushes keep failing does not make the others stale
  (they admit without its unflushed spend, which it still counts itself); a lost commit acknowledgement over-counts up
  to one tick; the period is the UTC month only; the ledger starts at the upgrade (spend before it is on the pages but
  not in the budget counter).
- On a loopback bind, an unreadable or corrupt secret file makes sign-in fail with a 500 rather than failing at
  startup. It fails closed. Setting `CC_SECRET_KEY` avoids it.
- Compile checkpoint: a crash loses at most about the last second of new items (they compile cold); a pin written by
  one replica less than a second before another replica serves the conversation can be missed; the three shared tables
  have no row-level security policy yet; trace rows still carry an unkeyed hash of the first message as the
  conversation key. Details in [cache-recovery.md](cache-recovery.md).
- Embedded SDK ([embedded-sdk.md](embedded-sdk.md)): it is not enforcement against the application's owner (the application
  holds the provider key). A resent conversation history is moderated as if all of it were new (a `warn` can repeat);
  the guard's tool-call loop checks and subagent slot queue are not run; prompts are not scored; Node does not compress.
  Both placements miss secret and PII scanning in list-form system prompts, list-form `tool_result` content, OpenAI
  requests and whole OpenAI replies, and secrets in an OpenAI stream are recorded but still reach the client; moderation,
  guards, the vault and compression act on Anthropic requests only (carried to the wider-context-types work). A registry
  of about 7,000 or more registered tool names makes a bundle exceed 512 KiB (`bundle_too_large`, fail closed). When the
  application's base URL is a registered outbound gateway the gateway metadata header is not added, so reconciliation
  cannot match those calls (R4). A host renewed after `host_conflict` leaves one lease charged in full. A removed signing
  key stays trusted by a running host until it refetches keys.
- Framework middleware ([framework-middleware.md](framework-middleware.md)): what an allowed tool does, tool outputs until
  the next model call, handoff execution in the OpenAI Agents SDK, LLM calls a tool makes with a client the middleware
  never saw, framework memory and checkpointers, and a Claude Code CLI redirected around the relay by settings files or a
  key helper (detected after the turn, not prevented) are outside what it governs. The OpenAI Responses API, Bedrock,
  Vertex, Gemini, Ollama and LiteLLM models are refused, not governed. The relay's latency bound was measured on Windows
  only.
- Release builds come only from `.github/workflows/release.yml` (a `v*` tag equal to the application version, after
  every suite in `.github/workflows/ci.yml` passes), with SBOMs and `SHA256SUMS`. Open risk: PyO3 0.22 supports Python
  up to 3.13, and the macOS and Windows wheel jobs use `--find-interpreter`, which may pick a 3.14 interpreter.

## Settings reference

| Name | Where | Default |
|---|---|---|
| `CC_ADMIN_PASSWORD` | dashboard | unset: a random first password on loopback |
| `CC_SECRET_KEY` | dashboard | unset: `CC_DASHBOARD_SECRET_PATH` file, created on loopback |
| `CC_DASHBOARD_SECRET_PATH` | dashboard | `~/.context-compiler/dashboard-secret.key` |
| `CC_DASHBOARD_USERS_PATH` | dashboard | `~/.context-compiler/dashboard-users.json` |
| `CC_DASHBOARD_API_KEY` | dashboard | unset |
| `CC_TRUSTED_PROXIES` | dashboard | unset: the TCP peer is the client |
| `CC_OUTBOUND_PROXY` | dashboard, proxy (outbound senders) | unset: direct |
| `CC_DASHBOARD_PUSH_TOKEN` | dashboard and remote proxies | unset |
| `CC_DASHBOARD_CORS_ORIGINS` | dashboard | unset (no CORS) |
| `CC_DASHBOARD_HOST` | dashboard (`create_app`) | `127.0.0.1` |
| `CC_DASHBOARD_ALLOWED_HOSTS` | dashboard | unset: loopback names only; required off loopback |
| `CC_DASHBOARD_READ_ONLY` | dashboard | off (`1` turns it on) |
| `CC_TOKEN_EXPIRY_HOURS` | dashboard | 24 |
| `CC_INSTALL_MODE` | dashboard, proxy (and handoffs) | unset: `local` on loopback, `shared` otherwise |
| `CC_LOCAL_WORKSPACES` | dashboard | on (`off`, `0`, `false`, `no` switch the local-mode workspace hierarchy off) |
| `CC_PROXY_HOST` | proxy | `127.0.0.1` |
| `CC_PROXY_STORE_CONTENT` | proxy | off |
| `CC_PROXY_DEBUG_LOG` | proxy | off |
| `CC_PROXY_DEBUG_LOG_MAX_MB` | proxy | 50 |
| `CC_VAULT` | proxy | on (`0` turns the PII vault off) |
| `CC_VAULT_KEY` | proxy | unset: the key file is used |
| `CC_VAULT_KEY_PATH` | proxy | `~/.context-compiler/vault.key` |
| `CC_VAULT_TYPES` | proxy | Claude Code `email,ssn,credit_card`; other clients all PII types |
| `CC_MODERATION` | proxy | on (`0` turns content moderation off) |
| `CC_MODERATION_FAIL` | proxy | unset (fail open; `closed` blocks the request on any moderation error) |
| `CC_MODERATION_LEXICON` | proxy | unset (built-in lexicon only) |
| `CC_ENCRYPTION_KEY` | proxy and dashboard | unset (no vault values, no restore) |
| `CC_PROXY_CHECKPOINT` | proxy | on (`0` turns the compile checkpoint off) |
| `CC_CHECKPOINT_KEY`, `CC_CHECKPOINT_KEY_FILE` | proxy | local: `~/.context-compiler/checkpoint.key`, created; shared: required, same on every replica |
| `CC_CHECKPOINT_STORE` | proxy | `file` (local), `postgres` (shared) |
| `CC_CHECKPOINT_DIR` | proxy | `~/.context-compiler/checkpoint` |
| `CC_CHECKPOINT_TTL_S` | proxy | 7200 (600 to 172800) |
| `CC_MCP_SECRET_<NAME>` | proxy and dashboard | unset (an upstream credential named by `env:CC_MCP_SECRET_<NAME>`) |
| `CC_MCP_SECRETS_DIR` | proxy and dashboard | unset (`file:` references refused) |
| `CC_MCP_ALLOWED_HOSTS` | proxy and dashboard | unset: any `https` host |
| `CC_MCP_ALLOWED_ORIGINS` | proxy | unset: no browser origin |
| `CC_MCP_MAX_STREAM_S` | proxy | 3600 (`0` = no limit) |
| `CC_MCP_ALLOW_LOOPBACK_HTTP` | proxy and dashboard | off (`1` for tests and the demo only) |
| `CC_A2A_PUBLIC_URL` | proxy | unset: the request's own host; push off |
| `CC_A2A_SECRET_<NAME>`, `CC_A2A_SECRETS_DIR` | proxy and dashboard | unset (`file:` references refused) |
| `CC_A2A_ALLOWED_HOSTS` | proxy and dashboard | unset: any public `https` host |
| `CC_A2A_ALLOW_LOOPBACK_HTTP` | proxy and dashboard | off (`1` for tests and the demo only) |
| `CC_A2A_ALLOWED_ORIGINS` | proxy | unset: no browser origin |
| `CC_A2A_FILE_URL_HOSTS` | proxy | unset: `url` parts in answers replaced by a marker |
| `CC_A2A_PUSH_ALLOWED_HOSTS` | proxy | unset: push off |
| `CC_A2A_SIGNING_KEY` | proxy | unset: no card (`503 a2a_not_configured`), `cc_jwt` forwards refused |
| `CC_A2A_PAIRWISE_KEY` | proxy | unset: `cc_jwt` forwards refused |
| `CC_A2A_ISSUER` | proxy | `CC_A2A_PUBLIC_URL` |
| `CC_GW_SECRET_<NAME>` | proxy and dashboard | unset (a credential named by `env:CC_GW_SECRET_<NAME>`) |
| `CC_GATEWAY_SECRETS_DIR` | proxy and dashboard | unset (`file:` references refused) |
| `CC_GATEWAY_ALLOWED_HOSTS` | proxy and dashboard | unset: any `https` host |
| `CC_GATEWAY_ALLOW_LOOPBACK_HTTP` | proxy and dashboard | off (`1` for tests and the demo only) |
| `CC_RUNTIME_SIGNING_KEY` | dashboard | unset: `/api/runtime/*` answers `503 runtime_not_configured` |
| `CC_RUNTIME_SECRETS_DIR` | dashboard | unset (`file:` references refused) |
| `CC_RUNTIME_ISSUER` | dashboard, embedded hosts (pinned) | `inst_default` |
| `CC_RUNTIME_ALLOW_LOOPBACK_HTTP` | embedded hosts | off (`1` for tests and the demo only) |
| `CC_URL`, `CC_TOKEN`, `CC_CLIENT_ID`, `CC_CLIENT_SECRET`, `CC_WORKSPACE` | embedded hosts | unset: the SDK stays in local mode |
| `CC_RUNTIME` | embedded hosts (`context_compiler.auto`) | unset (`embedded` routes the vendor clients through the runtime) |
| `--reset-admin-password` | `cc-dashboard` | n/a |
| `--redact-legacy-content` | `cc-dashboard` | n/a |

## Proxy: Host and Origin checks (DNS rebinding, cross-site requests)

In local mode the proxy adds this machine's provider key to a request that carries no credential, so a web page must
never be able to send requests through it. A page can reach a loopback port in two ways: by rebinding its own DNS name
to `127.0.0.1` (the browser then sends the page's name as `Host`), or by a plain cross-site request (the browser then
sends the page's `Origin`, or `Sec-Fetch-Site: cross-site`). A page cannot forge either header. The proxy checks both
on every request, before anything is read, forwarded or recorded and before any key is added
(`python/context_compiler/proxy_origin.py`).

| Check | Applies | Passes | Refused with |
|---|---|---|---|
| Host | local mode always; shared mode only when `CC_PROXY_ALLOWED_HOSTS` is set | `localhost`, any IP address literal (a rebinding page can only send a name), a name listed in `CC_PROXY_ALLOWED_HOSTS`, a request with no `Host` header | `403 host_not_allowed` |
| Origin | both modes, every route except the MCP and A2A gateways (they keep `CC_MCP_ALLOWED_ORIGINS` and `CC_A2A_ALLOWED_ORIGINS`) | no `Origin` header (Claude Code, Codex, the SDKs, curl), or one listed in `CC_PROXY_ALLOWED_ORIGINS` | `403 origin_not_allowed` |

A request with no `Origin` is still refused `origin_not_allowed` when the browser marked it `Sec-Fetch-Site: cross-site`
or `same-site` (an image or link on another site). The refusal is in the client's own error shape, its message starts
with `AgentQila: host_not_allowed` or `AgentQila: origin_not_allowed`, it carries `x-should-retry: false`,
and it never echoes the header's value. `/__cc_status` reports `origin_guard` (what is enforced, how many entries each
list holds, refusals by code).

| Setting | Default | Meaning |
|---|---|---|
| `CC_PROXY_ALLOWED_HOSTS` | unset | Comma list of names the proxy is reached under: `name` (any port) or `name:port`. Wildcards are not supported. |
| `CC_PROXY_ALLOWED_ORIGINS` | unset: no browser origin | Comma list of `scheme://host[:port]` (and `null` if you must) allowed to call the proxy from a browser. |

An entry that is not valid is logged at start, listed under `origin_guard.invalid_settings`, and ignored (it allows
nothing).

What changes on upgrade:

- Local mode reached under a DNS name other than `localhost` (for example `http://devbox.lan:8760` or a container
  service name such as `http://proxy:8760`) is refused until that name is in `CC_PROXY_ALLOWED_HOSTS`. `localhost`,
  `127.0.0.1`, `[::1]` and the machine's IP address need nothing.
- A browser page or a browser-based client that calls the proxy directly is refused in both modes until its origin is
  in `CC_PROXY_ALLOWED_ORIGINS`. The proxy sends no CORS headers, so such a page could not read replies before either.
- Shared mode behind a reverse proxy needs no change: Host is not checked there unless you list names. To turn the
  check on, set `CC_PROXY_ALLOWED_HOSTS` to the public name the reverse proxy forwards as `Host` (with the shipped
  nginx template, `CC_PROXY_HOSTNAME`) plus any internal name health checks or other services use.

Limits: these checks stop a browser from being used against the proxy. They are not authentication: anything else that
can reach the port can send any `Host` it likes, which is why the proxy listens on loopback by default and shared mode
requires workspace tokens. The proxy's own loopback-only endpoints (`/__cc_status`, `/__cc_shutdown`, `/__cc_whoami`)
keep their stricter rule (loopback peer and loopback `Host`).
