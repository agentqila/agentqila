# MCP gateway (shared mode)

The proxy can stand between an agent and a **remote MCP server**. The agent talks MCP to an AgentQila URL; the
gateway decides what the agent may see and call, keeps the server's credential, and quarantines the server when its
tool definitions change. Teams never hold the upstream credential.

It is part of the proxy (`proxy/cc_proxy.py`) and answers at `/mcp/<workspace id>/<server name>`. It runs in **shared
mode only**: in local mode every `/mcp` request is `404 mcp_gateway_shared_only`. Every decision about a message is made
in Rust (`cc-catalog`, contract 6, `mcp_gate`); Python carries the HTTP, the database and the records.

Contents: [What it does](#what-it-does) · [Set up a server (org admin)](#set-up-a-server-org-admin) ·
[Connect a client](#connect-a-client) · [What an agent sees](#what-an-agent-sees) ·
[Quarantine and approval](#quarantine-and-approval) · [Records](#records) · [Settings](#settings) ·
[Limits](#limits) · [Checks](#checks)

## What it does

| Question | Answer |
|---|---|
| Which tools can an agent list and call? | Only those the existing tool-access decision allows for `mcp__<server>__<tool>`: the same grants as for LLM tool calls ([security.md, "Tool filtering"](security.md#tool-filtering-shared-mode)). A per-tool registration overrides the server's; an [asset grant](security.md#asset-grants-shared-mode) opens one tool. |
| Who holds the server's credential? | The proxy, as a reference to a secret (below). It is added to upstream requests only; the agent's AQ token is never forwarded. |
| What if the server quietly changes a tool? | The server is quarantined on every replica until an org admin approves the new definitions. |
| What is recorded? | Content-free decision rows (below). Never arguments, results, definitions, URLs or session ids. |

## Set up a server (org admin)

1. **Register the server as an asset** (Account › Tools, kind `mcp_server`). The asset's name is the path segment and
   the key prefix `mcp__<name>__`. A gateway row is refused for a name containing `__`, equal to another gateway server's or able to shadow it;
   once a row exists, registering another `mcp_server` asset with such a name is refused too. Choose the schema carefully:
   the registration's grants decide whether the server **as a whole** is allowed (resources and prompts, below).
2. **Add a gateway row** (Account › Tools › MCP gateway, or `POST /api/account/mcp-servers`, org admins only) with:
   - `endpoint`: `https://` only, no user info or fragment. If `CC_MCP_ALLOWED_HOSTS` is set (comma-separated suffixes
     that start with a dot), the host must end with one of them.
   - `credential_ref` (optional; servers without authentication need none): `env:CC_MCP_SECRET_<NAME>` or
     `file:<path inside CC_MCP_SECRETS_DIR>`. Anything else, including a secret value, is refused (400). The value is
     read when used and is never stored, returned or logged. If a set reference cannot be read, requests get
     `503 upstream_credential_unavailable`.
   - `credential_header` (optional): the header the secret is sent in. The default is `Authorization: Bearer <secret>`.
     Hop-by-hop, routing, cookie and MCP headers are refused.
   - `probe_ttl_s` (15 to 3600, default 60): how long a replica trusts its last look at the server.
3. The create answer says whether the first probe **observed** the server. A server whose probe failed stays
   `pending` and is probed again by Probe in the same tab or by the first request.
4. **Review and approve.** The server is `pending` until an org admin opens Review (the observed tools and prompts,
   their definitions and the server's instructions), then approves **that digest**. Until then every list and call
   answers `server_pending`.

Editing the endpoint or the credential reference resets the server to `pending` and withdraws it everywhere. Deleting a
row withdraws it as well. Each write waits for the replicas' acknowledgement (`replicas: {acked, pending}` in the answer).

### Who may approve

The route accepts an org admin, or a caller who holds `manage` on the server's asset in the workspace named by the
`X-CC-Workspace` header. In practice **approval is org-admin only today**: the role ceiling in `cc-catalog` caps a
grant at the caller's role, and only the `admin` role reaches `manage`. A viewer who holds `manage` on the asset is
answered `403 manage_required`. The asset-manager path is coded and starts working if the role ceilings change.

### Not supported

- **Servers on an internal network.** An endpoint whose address literal is private, shared (100.64.0.0/10), unique
  local (IPv6 ULA), link-local, unspecified, multicast or reserved, or an IPv6 form that embeds an IPv4 address, is
  refused at registration; the name is resolved again at every connection and every resolved address is checked, and
  the connection goes to the checked address (so DNS rebinding cannot swap it). Redirects are never followed. Put such
  a server behind a public, authenticated front end. `CC_MCP_ALLOW_LOOPBACK_HTTP=1` allows loopback addresses over
  `http` or `https` and exists for tests and the demo; do not set it on a real install.
- **stdio servers** (a local process). Deferred. A server that handles sensitive data should be remote anyway, with its
  own authentication, so the credential stays on the proxy.
- **Per-user identity upstream.** One credential per server (OBO / per-user tokens come later).

## Connect a client

The URL is `<proxy public URL>/mcp/<workspace id>/<server name>` (set the proxy URL in Account › Settings; the
workspace's Tools page shows the URL and a copy button). The client sends a AQ token as a bearer: a workspace token
(Workspaces and tokens) or a service principal's access token. The token's workspace must be the workspace in the URL.

Claude Code:

```bash
export CC_TOKEN=ccwt_...        # a workspace token for this workspace
claude mcp add --transport http acme "https://cc.example.com/mcp/<workspace id>/acme" \
  --header "Authorization: Bearer ${CC_TOKEN}"
```

`.mcp.json` (the token stays in the environment):

```json
{"mcpServers": {"acme": {"type": "http", "url": "https://cc.example.com/mcp/<workspace id>/acme",
                         "headers": {"Authorization": "Bearer ${CC_TOKEN}"}}}}
```

Any MCP client that speaks **Streamable HTTP** (protocol versions 2025-03-26, 2025-06-18 and 2025-11-25) and can send
a bearer header works. The client's `Mcp-Session-Id` is the gateway's, valid on every replica, bound to the token's
principal, credential, workspace and server, and ends after 1 hour idle or 24 hours. A replica caches a session for up to
30 s, so a session closed (`DELETE`) on one replica stays usable on another for up to 30 s, for the same principal and
credential. A request with another
principal's session id, or an unknown or expired one, is `404 session_not_found` (the client initializes again).
`DELETE` ends the session.

Browsers: a request with an `Origin` header is refused (`403 origin_not_allowed`) unless the origin is listed in
`CC_MCP_ALLOWED_ORIGINS` (exact match, comma-separated, default empty). Agents send none.

## What an agent sees

| Request | Answer |
|---|---|
| `tools/list` | Only the allowed tools, from the approved snapshot, in one page, no `nextCursor`. A server-side description or schema is whatever was approved. |
| `tools/call` of an allowed tool | Forwarded; the answer passes unchanged. Results and arguments are not inspected here. |
| `tools/call` of a tool that is not allowed | HTTP 200 with a JSON-RPC error (code -32003), the message is the reason (`no_grant`, `not_in_snapshot`, `invalid_tool`, ...); **nothing is sent upstream** and the arguments are not echoed. |
| `resources/list`, `resources/templates/list`, `prompts/list` | The list, only when the **server as a whole** is allowed (every tool the server exposes passes) and approved; otherwise an empty list. |
| `resources/read`, `resources/subscribe`, `prompts/get`, `completion/complete` | Forwarded only under the same whole-server rule, otherwise a JSON-RPC error. `prompts/get` also needs the prompt in the approved snapshot. |
| any list or call while the server is `pending` or `quarantined` | JSON-RPC error `server_pending` / `server_quarantined`. |
| probe of the server fails (timeout 10 s, HTTP error, invalid or oversized answer) | `upstream_unavailable` (refused, not quarantined). Every probe failure code is answered alike; the detail is in the proxy log. |
| a method outside the allow-list (for example `tasks/*`), a JSON-RPC **batch**, a malformed message | `method_not_permitted` / `invalid_request` / `parse_error`; batches are refused. |

The initialize answer carries the **approved** instructions, not the live ones, and the client's `sampling`,
`elicitation` and `roots` capabilities are removed before the server sees them. **A server can never request anything
from the client**: every server-to-client request (sampling, elicitation, roots, ping) is dropped and counted.
`list_changed` notifications pass and make that replica probe again; `resources/updated` and `resources/list_changed`
pass only under an allowing server verdict.

Resources and prompts are not individually grantable (per-resource and per-prompt grants come in R5): the server-level
verdict is the only decision that bounds "everything this server offers".

HTTP-level refusals carry `{"error": "<code>"}`: 401 `credential_required` / `invalid_credential`; 403
`workspace_mismatch`, `origin_not_allowed`, `principal_required`, `unregistered`; 404 `unknown_server`,
`session_not_found`, `mcp_gateway_shared_only`; 400 `session_required`, `parse_error`,
`unsupported_protocol_version`; 413 `body_too_large`; 502 `upstream_unavailable`; 503 `tool_policy_unavailable`,
`gateway_busy`, `attribution_unavailable`, `upstream_credential_unavailable`, `session_store_unavailable`,
`ambiguous_server`.

## Quarantine and approval

A replica probes the server on its own session: `initialize`, every `tools/list` page and, if the server advertises
prompts, every `prompts/list` page, then closes the session. The probe's canonical form (tools and prompts sorted by
name, keys sorted, `_meta` removed, plus the server's instructions) is hashed with SHA-256. This digest, not the
client-visible list, is what an admin approves. Resources are not part of it (they change legitimately).

- A probe whose digest differs from the approved one **quarantines** the server: that replica refuses at once, and
  the same transaction writes `status = quarantined`, bumps the auth epoch and notifies every replica. Calls to any of
  the server's tools, granted or not, are refused `server_quarantined` until a new digest is approved.
- Any change to a tool or prompt description, schema or annotation, to a name, or to the instructions changes the digest.
  Key order, whitespace and `_meta` do not.
- The Review dialog shows what changed (added, removed and changed tool and prompt names; instructions changed or not)
  next to the old and new definitions. **Approve** is bound to the digest that was reviewed; if a newer observation
  exists the answer is `409 snapshot_changed` and the dialog reloads.
- Removing the grant, unregistering the tool or lowering a role withdraws on every replica in the same way as for LLM
  tool calls.

### The detection window

A replica checks the server **at most once per `probe_ttl_s`** (default 60 s), or at once after a `list_changed`
notification that reaches it. A tool changed *silently* (no notification) can therefore go unnoticed for up to
`probe_ttl_s` on a replica that still holds a fresh probe. After a re-approval the notification reaches every replica:
one whose cached probe is of a digest other than the newly approved one probes again on its next request (once per
approval), so it serves the approved list without waiting for `probe_ttl_s`. A replica whose cached probe already
matches the approved digest does not probe again on unrelated notifications. Lower `probe_ttl_s` (minimum 15) for servers that matter most.

## Records

Decisions go to `cc_tool_access_decisions` with two phases: `mcp_list` (outcome `withheld`, one row per tool taken out
of a list, keyed `mcp__<server>__<tool>`; one row keyed `mcp__<server>__` when a whole-server answer is emptied) and
`mcp_call` (outcome `refused`). Reasons are the tool decision's (`no_grant`, ...) plus `server_quarantined`,
`server_pending`, `not_in_snapshot`, `method_not_permitted`, `invalid_tool`, `upstream_unavailable`. Allowed calls are
counted in the per-minute counts. Rows hold ids, the key and codes: no arguments, results, definitions, URLs, secrets
or session ids. Members see their own rows; workspace admins all rows of the workspace.

A decision row links to a **run** only when the request carries the run header (`X-Claude-Code-Session-Id`) and that
run already belongs to the caller's workspace; otherwise `run_id` is empty. The gateway never creates or counts a run.

The proxy's `/__cc_status` has an `mcp_gateway` section: servers by status, probe ages by server id, probe and failure
counts, cached sessions, dropped server requests, refusals by reason and busy answers. It holds no endpoint, reference
or session id.

## Settings

| Setting | Where | Meaning |
|---|---|---|
| `CC_MCP_SECRET_<NAME>` | proxy and dashboard environment | an upstream credential, named by `env:CC_MCP_SECRET_<NAME>` |
| `CC_MCP_SECRETS_DIR` | both | the directory `file:` references must stay inside (symlinks resolved) |
| `CC_MCP_ALLOWED_HOSTS` | both | optional host suffix list for endpoints (each entry starts with a dot) |
| `CC_MCP_ALLOWED_ORIGINS` | proxy | exact `Origin` values that may call (default none) |
| `CC_MCP_MAX_STREAM_S` | proxy | longest an SSE stream may stay open (default 3600 s, 0 = no limit); the stream is then ended and its slot freed |
| `CC_MCP_ALLOW_LOOPBACK_HTTP` | both | `1` allows loopback upstreams; tests and the demo only |

The dashboard probes once when a row is created or when an admin presses Probe, so it needs the same
`CC_MCP_SECRET_*` / `CC_MCP_SECRETS_DIR` values as the proxy.

## Limits

- Request bodies up to 4 MiB; upstream responses and SSE events up to 16 MiB; a probe reads at most 2 MiB, 4096 tools
  and 1024 prompts, and a canonical snapshot may not exceed 1 MiB. Connect 5 s, first byte 30 s, a forwarded
  exchange answered with JSON 60 s, SSE idle 300 s, and `CC_MCP_MAX_STREAM_S` overall. At most 256 gateway streams
  per replica (`503 gateway_busy`). A client that hangs up frees its stream slot; an upstream read that is blocked on
  Windows may end only at its next event or the idle timeout, but the slot and the client's stream are already gone.
- Streamable HTTP only; JSON-RPC batches are refused; an upstream that negotiates another protocol version fails
  the probe.
- A schema number beyond the precision of a 64-bit float is hashed as that float: two schemas that differ only in such
  digits have the same digest. Known limitation.
- **One trust domain per install.** The gateway is one trust domain per install. On a multi-organization install any
  org admin could edit, delete or approve any gateway row, point a row at any `env:CC_MCP_SECRET_*` reference, and an
  exact `mcp__<server>__<tool>` tool asset opens that server's tool. Not reachable today (a single organization);
  carried to the multi-organization work.
- In shared mode the LLM tool policy also reads `cc_mcp_servers`; a failed read answers `503 tool_policy_unavailable`.
- **Multi-organization installs:** the gateway rows and the Account routes are install-wide today. An org admin of one
  organization can see the other's gateway rows through the Account console; per-organization separation of these
  routes comes with the multi-org work.
- Results are not inspected (content inspection belongs to the guard, later); per-resource and per-prompt grants (R5),
  per-user upstream identity and OBO token exchange (R4), an A2A gateway (R4) and AQ's own MCP OAuth metadata (clients
  send a AQ bearer header in R3) are out of scope for this release.

## Checks

```bash
# the demo: pending -> approve -> grants -> quarantine on two replicas -> re-approve -> revoke
python demo/c3/mcp_permissions.py            # needs CC_TEST_POSTGRES_DSN; ends with PASS: MCP tools are governed
python -m pytest python/tests/test_mcp_gateway.py python/tests/test_proxy_mcp_gateway.py -q
```
