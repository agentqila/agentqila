# Client profiles

**Limit first:** without an upstream allow-list the proxy has one global upstream (`CC_UPSTREAM`, default
`https://api.anthropic.com`) and a profile's `upstream` and `auth` are ignored. With `CC_UPSTREAMS_FILE`
([providers.md](providers.md#several-upstreams-in-one-proxy-cc_upstreams_file)) one proxy fronts Anthropic and OpenAI
at once and `upstream` and `auth` are **enforced** per request (below).

A **client profile** is the set of per-client settings: compression level, whether content is stored, debug logs,
prompt scoring, tool policy and more. The proxy picks one profile per request from configuration. A profile can only narrow what the
install already allows; it can never turn a protection off or an install-wide setting on.

This page describes what is built and enforced today, field by field.

## Configuration

Set `CC_CLIENTS_FILE` to a JSON or YAML file. The file is optional: with no file the built-in profiles (below)
apply, and behaviour is unchanged from before profiles existed, except that Codex now runs at O0.

- **Managed file** (when `CC_CLIENTS_FILE` is unset): `~/.context-compiler/clients.json`, the dashboard's state
  folder. The dashboard's Connect > Clients & routing page adds, edits, deletes, resets and reverts profiles in it
  (admin role; validated by the same Rust check as `aq profile check`; every save audited first, the previous file kept
  as `clients.json.bak.<UTC time>`, the last 10). The proxy uses it when it exists; it not existing changes nothing
  (built-ins only). `CC_CLIENTS_FILE`, when set, always wins and the page then edits nothing. A proxy started before
  this support existed needs **one restart** to learn the managed location; after that, saves hot-reload.
  (`CC_CLIENTS_MANAGED_FILE` moves the managed file; the tests use it.)
- The file is **hot-reloaded**: the proxy checks the file's modification time at most once a second and re-reads it
  when it changed. A file that fails validation is refused as a whole and the previous table stays in force. The
  refusal is reported with fixed codes only, never file contents.
- Check a file before you deploy it: `aq profile check <file>` exits 0 when it is valid and 2 when it is refused; it
  prints issue codes and field names only (or `refused: file_unreadable`). `aq profile show --client <id>` prints the
  effective profile of one client as JSON (exit 1 for an unknown id).
- Shape: `{"schema": "cc.clients/1", "clients": {"<id>": {profile}}, "default_client": {profile without match}}`.
  All keys are optional. For a built-in id (`claude_code`, `codex`) the file is merged into the built-in profile
  object by object (`match`, `tools`, `mcp`, `agents`, `peers`): a field you leave out keeps the built-in value. A new
  id, or `default_client`, takes the safe default for every field you leave out.
- A profile holds no secret values. A value that looks like a credential is refused (`secret_in_profile`); `auth`
  takes a reference only.

## Fields

| Field | Values | Enforced today? |
|---|---|---|
| `match.routes` | list of paths, each starting with `/` | used to pick the profile |
| `match.user_agent` | list of lowercase, non-empty tokens | used to pick the profile |
| `level` | `O0`, `O1`, `O2`, `O3` | **yes** |
| `content_storage` | `true`, `false` | **yes** (narrow only) |
| `debug_logs` | `true`, `false` | **yes** (narrow only) |
| `protection.privacy_mode` | `standard`, `encrypted`, `sealed`, or null (inherit) | **yes** (tighten only), on every capture path |
| `protection.content_storage` | `on`, `off`, or null | **yes** (tighten only) |
| `protection.debug_logs` | `on`, `off`, or null | **yes** (tighten only) |
| `prompt_scoring` | `off`, `workspace`, `on` (a boolean is also read: `true` is `on`) | **yes** (narrow only) |
| `tools.mode` | `gate`, `deny_all` | **yes** |
| `tools.additional_tools` | `gate`, `deny_all` | **yes** (Responses `additional_tools`) |
| `tools.allow` | list of tool names | validated, not enforced |
| `upstream` | an upstream id of `CC_UPSTREAMS_FILE`, or null (the path family's default) | **yes** with an upstream file |
| `auth` | `proxy_key`, `passthrough`, or `ref:<name>` (null: `passthrough`) | **yes** with an upstream file |
| `mcp.mode`, `mcp.servers` | `deny` or `allow_listed`; a list | gateway and inline provider MCP dispatch restrictions |
| `agents.reach` | `none`, `listed`, `all` | outgoing A2A gateway restriction |
| `agents.may_call`, `agents.may_be_called_by` | lists | outgoing registered names; inbound verified principal IDs with a host target binding |
| `unknown_items` | `refuse`, `scan_and_forward`, or unset (the built-in default for the id: `scan_and_forward` for `codex`, `refuse` for every other id and the default profile) | **yes** (Responses items of a type the proxy does not know; see [Unknown items](#unknown-items)) |
| `agents.max_depth` | integer 0 to 3 (above 3 is refused as `depth_over_cap`) | minimum of profile and catalog depth ceilings |
| `agents.peers.reach`, `agents.peers.allow` | `none`, `listed`, `all`; a list | validated, not enforced |

There is no `tools.mode: off`: a profile cannot switch the tool gate off. MCP and outgoing A2A restrictions only narrow existing catalog authorization. Peer transport remains unsupported and refused; a profile never enables it.

`upstream` and `auth` (only with `CC_UPSTREAMS_FILE`; without it the single `CC_UPSTREAM` and the existing credential
rules apply, exactly as before):

- `upstream` names the allow-list row the request goes to; null takes the default row of the request path's family.
  The row must serve that family: a profile cannot send `/v1/messages` to an OpenAI row (400 `unsupported_provider`).
  An id the allow-list does not have is refused the same way. Nothing the client sends chooses the row.
- `auth: passthrough` (and null): the client's own provider credential (`Authorization`, `x-api-key`, Codex's
  ChatGPT account headers) goes to the routed upstream only, as sent. Without one, the routed upstream's install key is
  set in its wire style (`x-api-key` for Anthropic, `Authorization: Bearer` for OpenAI). A credential unmistakably
  shaped for the other provider (`sk-ant-...` toward OpenAI, `sk-proj-...` toward Anthropic) is refused 400
  `credential_provider_mismatch` and never forwarded.
- `auth: proxy_key`: the client's `Authorization`, `x-api-key` and `chatgpt-account-id` are dropped and the routed
  upstream's install key is set. No install key for that upstream: 503 `provider_key_missing`, nothing sent.
- `auth: ref:<name>`: as `proxy_key`, with the key the routed upstream row registers under `refs.<name>`. A name
  that row does not register (another row's is never borrowed): 503 `credential_ref_unavailable`, nothing sent.
- A request carrying a AQ workspace token (shared mode) keeps the token rules: the token is stripped wherever it
  sits and the routed row's install key is set (or the outbound gateway's plan); the profile's `auth`, including a
  `ref:`, is ignored for it.
- The User-Agent is not authentication: a `proxy_key` (or `ref:`) profile hands its key to any client that can send
  its User-Agent on its route. By design; use shared mode with tokens where that matters. In shared mode there is no
  per-workspace upstream registration yet: any token holder reaches any enabled row.
- For a path both providers have (`/v1/models`, `/v1/files`) the User-Agent chooses the profile and so the row.
- `proxy_key` and `ref:` drop `Authorization`, `x-api-key`, `api-key`, `x-goog-api-key` and `chatgpt-account-id`.

What the enforced fields do:

- `level`: the level used for a request is the lower of the level the proxy would use anyway (its configured level,
  lowered adaptively under context pressure) and the profile's `level`. A profile can cap compression, never raise it.
- `content_storage`, `debug_logs`: the effective setting is the install setting AND the profile. A profile with `true`
  does nothing if the install has it off (`CC_PROXY_STORE_CONTENT`, `CC_PROXY_DEBUG_LOG`). A profile with `false`
  turns it off for that client's requests, including the background evaluation's use of content.
- `protection`: the client profile is the last protection level: install floor, then organization, then workspace, then the
  client profile, and the strictest value wins (Rust `cc_safety::privacy::resolve_protection`). It can only tighten: `off`
  for content storage or debug logs, `encrypted` or `sealed` for the privacy mode. A looser value is shown as raised by the
  level above and never applied. `content_storage: false` and `protection.content_storage: "off"` mean the same; the stricter
  of the two applies. Unknown keys inside `protection` are refused like the rest of the schema. The dashboard shows the
  result and its source under Safety > Protection (`clients`) and on the profile in Connect > Clients & routing.
  Privacy mode on a profile is enforced on every capture path (decision P12): the request thread reads the matched
  client's floor, the evaluation thread gets it through a copied context, the scoring worker (prompt usage, judge scores,
  readiness records) carries it from the request that queued the job, and the trace writer (run title) reads it from the
  trace. The strictest of workspace and profile is always Rust's (`privacy_resolve`). The editor offers Inherit, Encrypted
  and Sealed; stored content is not re-encrypted, only content written from then on.
- `prompt_scoring`: `off` stops scoring that client's prompts. `workspace` and `on` never force scoring on; the install
  and workspace settings still decide.
- `tools.mode: deny_all` (or `additional_tools: deny_all`): a request that carries `tools`, `functions`, `mcp_servers`
  or Responses `additional_tools` is refused before it is forwarded, with HTTP 403 and the code
  `client_tools_denied`. The response contains no profile text. A request without tools passes. With `gate` the
  ordinary tool gate runs as before. (`mcp_servers` counts as tools here so a deny-all client cannot reach tools
  through an MCP connector. That is not MCP enforcement.)

## Unknown items

A newer client can send, or receive, a Responses item whose `type` the proxy does not know yet (Codex 0.167 added
`configuration_update` and new compaction items in one day). `unknown_items` decides what happens:

- `refuse` (the default everywhere): the request is refused 400 `responses_item_unsupported`; a reply item is replaced by
  a `[cc: output item "<type>" withheld: not governed]` notice. This is the strict rule.
- `scan_and_forward` (the built-in `codex` profile only): every string in the item is scanned like tool-result text
  (secret guard, PII, injection scan, moderation); the item is then sent on unchanged. It is never compressed or
  rewritten apart from a secret the guard blocks. The item is **scanned but not governed**: no rule reads its meaning.
- Never forwarded, in any mode: an unknown item with a tool-call shape (any of the keys `call_id`, `name`, `arguments`,
  `action`, `tool`, `tools`, `tool_calls`, `server_label`, at any depth), one nested deeper than 8 levels, or one with a
  string over 256 KiB. Tool calls must pass through the tool gate.
- Kill switch: `CC_UNKNOWN_ITEMS=refuse` in the proxy's environment forces `refuse` for every client, whatever a
  profile says. A profile cannot loosen it.

Each unknown type token (never content), with the client id, the client version from the User-Agent, the action and a
count, is listed in `/__cc_status.unknown_items` (at most 200 rows, in memory). Connect > Clients & routing shows one
line per new type and per client version seen for the first time. Run `scripts/codex_compat_check.py` before a deploy
(see [codex.md](codex.md)).

## How a request picks its profile

First match wins. Only the exact paths `/v1/messages` and `/v1/responses` are resolved today.

1. **Explicit client id**, from a trusted caller. Fail-closed: an id that names no profile gets the default, never a
   more permissive match. The proxy does not bind tokens to clients yet, so no request passes one today.
2. **Route** narrows the candidates: only profiles whose `match.routes` fit are considered. A route entry matches the
   request path as a suffix on a `/` boundary, case-sensitive. The proxy passes a normalised path: the query string
   is stripped and a trailing slash removed. A profile with no routes is never a candidate, so a spoofed User-Agent
   cannot reach it.
3. **User-Agent**: among the remaining candidates the longest matching `user_agent` token wins; a tie goes to the id
   that sorts first. A mismatched pair (route `/v1/responses` with a `claude-cli` agent) matches nothing and gets the
   default.
4. **Default.**

Built-in profiles:

| id | route | User-Agent token | level | content storage, debug logs | prompt scoring | tools | upstream / auth |
|---|---|---|---|---|---|---|---|
| `claude_code` | `/v1/messages` | `claude-cli` | O2 | allowed | workspace | gate | anthropic / passthrough |
| `codex` | `/v1/responses` | `codex` | O0 | allowed | workspace | gate | openai / passthrough |
| `embedded_sdk` | none (by name only) | none | O0 | allowed | workspace | gate | none / none |

`embedded_sdk` (shown as **Embedded SDK**) is the profile of an application that embeds the runtime with the Python
or Node SDK (`rt.connect`, `/api/runtime/*`). It is client-neutral: no Claude Code or Codex assumptions (no
`claude-cli` tool rules, no compression, no upstream of its own, since the application calls its provider itself),
the workspace tool policy decides each tool, MCP is denied and agents have no reach, as in the default. It has no
route or User-Agent match, so a proxied request never lands on it; it is chosen by name: an embedded run's client is
`embedded_sdk` unless the code passes a valid `client=` (the wrapping adapter's id, such as `openai`, is no longer
used as the client), and an application registered with connection method *Embedded SDK* and no profile gets it.
An operator file can override it like the other built-ins.

"Allowed" means the profile does not turn the setting off, so the install setting decides (see Narrow only).

The **safe default**: level O0, content storage off, debug logs off, prompt scoring off, `tools.mode: deny_all`, `mcp`
deny, `agents.reach: none`, `max_depth: 0`, no upstream and no auth mode.

### When the default applies

A built-in or operator profile that matched applies. A request that matched nothing gets the safe default **only when
the operator wrote `default_client`** in the file. Without it, unmatched clients (Cursor, SDK apps, anything else)
keep today's global behaviour, so adding this feature does not break them. `default_applied` in `/__cc_status`
shows which case is in force. If you want unknown clients locked down, write a `default_client`.

## What no profile can change

No profile field exists for request-time scanning, the secret guard, PII redaction, moderation, the tool gate itself,
the vault, budgets, or the provider controls. A file that names one, or an off-switch for one such as `scan_off`, is
refused as a whole with `control_disable_attempt`. An unknown key is refused as `unknown_field`.

## Narrow only

A profile restricts an install setting; it never enables one. `level` is `min(proxy level, profile level)`.
`content_storage`, `debug_logs` and `prompt_scoring` are the install setting AND the profile. An operator file cannot
make a client store content on an install that has content storage off.

## Recorded client name and status

The client name the proxy has always recorded (policy `client`, from its own detection of the system prompt,
User-Agent or SDK) is not changed by profiles. It still feeds vault types, PII redaction and policy rules. The profile
id is recorded beside it as `client_profile`, with `client_profile_matched_by` (`explicit`, `route`, `user_agent` or
`default`), on the request trace and in the run's usage metadata in memory. These two fields are not persisted to
the database yet, so the dashboard's client filter still uses the old detection.

`/__cc_status` has a `clients` object: `digest` (hash of the table in force), `profiles` (number of named profiles,
the default excluded), `default_applied` (whether an operator `default_client` is in force) and `last_audit` (the
last load's result: ok, issue codes, no values).

## Example

```yaml
schema: cc.clients/1
clients:
  claude_code:
    level: O1                 # cap Claude Code at O1; every other field keeps its built-in value
  codex:
    content_storage: false    # never store Codex content, even on an install that stores it
    prompt_scoring: off
default_client:               # unmatched clients get this instead of today's global behaviour
  level: O0
  tools:
    mode: deny_all
```

```powershell
aq profile check clients.yaml
aq profile show --client codex
$env:CC_CLIENTS_FILE = "clients.yaml"     # then start the proxy
```

## Behaviour changes

- Codex through the shared proxy now runs at O0: its requests are scanned and governed but not compressed. Raise it
  with `codex: {level: O2}` in the file (hot-reloaded).
- A client with `tools.mode: deny_all` that sends tools is refused with 403 `client_tools_denied`.
- With no `CC_CLIENTS_FILE`, nothing else changes.

## Known limits

- Only exact `/v1/messages` and `/v1/responses` resolve. A prefixed path such as `/openai/v1/responses` does not.
  `/v1/responses/compact` is not profiled either, so Codex compaction requests are not capped at O0 or narrowed.
- No token-to-client binding and no workspace ceiling exist yet, so explicit client ids and shared-mode narrowing by
  workspace are not live.
- If a client's level changes in the middle of a conversation, reuse of earlier compression results has not been
  checked against the new level.
- MCP and outgoing A2A restrictions are enforced at their supported dispatch boundaries. Peer transports remain unsupported and refused.
- `upstream` and `auth` are enforced only with `CC_UPSTREAMS_FILE`. The built-in `claude_code` auth is `passthrough`
  (it was labelled `proxy_key` while unenforced; the proxy has always forwarded Claude Code's own key or subscription
  bearer and set the install key only when none was sent).
- Codex with a ChatGPT sign-in needs the account backend row (`chatgpt`, disabled by default); until that slice ships
  only the legacy `scripts/codex_proxy.py` provides it (see [codex.md](codex.md)).


### Inbound agent profile bindings

`CC_AGENT_CLIENT_PROFILES` is a host-owned JSON object mapping registered catalog agent asset IDs to client profile IDs, for example `{"asset_00000000000000a1":"support-agent"}`. Define the target profile in `CC_CLIENTS_FILE` and list stable authenticated principal IDs in its `agents.may_be_called_by`. The gateway compares the last principal of the verified identity chain before probing or forwarding. Request metadata, headers and agent names cannot create this binding or impersonate a caller. Unknown profiles or malformed configured bindings fail closed. Unbound targets continue using catalog authorization and outgoing restrictions. This is explicit deployment configuration, not an automatically inferred relationship between profile names and agents.

MCP restrictions apply to the registered gateway server name and to inline `mcp_servers` / Responses MCP declarations. These checks are additional restrictions: matching a profile or supplying a server label confers no catalog privilege. User-Agent matching is not an authenticated client binding. Use the operator default to restrict unmatched callers; independently enforce catalog identity, grants and delegation at every hop.

For an applied MCP profile, inline MCP endpoints must exactly name a configured AQ gateway base followed by the verified workspace and allowed server name. Arbitrary remote endpoints carrying an allowed label are refused. Gateway bases come from the running gateway and host-owned `CC_MCP_GATEWAY_URLS`, not from request metadata.
