# Application use list

The use list answers one question per application: **which tools, MCP servers and skills may this application's
agents use?** It is observe-first: every application starts in `observe`, where nothing changes for its calls and
each call outside the list leaves a content-free *would deny* record, so an administrator can see what enforcing
would do before switching.

## Concepts

- **Ownership is not access.** The ownership tree (organization → department → workspace → application deployment →
  registered agents) says who administers what. The resource tree (organization → catalogs → namespaces → resources:
  tools, `mcp_server` assets, skills, prompts, datasets ...) says where a resource lives. A resource has one owner and
  is never copied into an application or a department.
- **The use list is a set of explicit grants**, not new ownership: an asset-level grant (`read` or higher) from a
  resource to the application's service principal, stored in the existing `cc_catalog_grants` table, on a resource
  whose catalog is bound to the application's workspace. A namespace- or catalog-wide grant still gives the access it
  always gave, but it is not a use-list entry: the list names resources one by one.
- **Agents only narrow.** A registered agent may keep a subset of the application's list; it can never add to it
  (`agent_cannot_widen`). An agent without a narrowing has the application's list; an agent with an empty narrowing
  may use nothing.
- **An empty list is deny-all**, never "inherit".
- **Any applicable deny wins.** The existing tool gate (grants, workspace bindings, roles, capability governance)
  decides first; the use list can only remove what that gate allows.
- **Scope.** An application of another workspace or organization is denied in both modes; a grant recorded for
  another organization never counts.
- **Rust decides** (`cc_catalog::use_list`). Python reads facts and persists; the dashboard shows the server's verdicts.

## Observe vs enforce

| | observe (default) | enforce |
|---|---|---|
| Call on the list | unchanged | unchanged |
| Call off the list | unchanged, plus one `would_deny` decision record (tool key, reason code, ids; no content) | withheld with the standard notice, decision record `withheld` |
| Call denied by the existing gate | denied (unchanged) | denied (unchanged) |
| Call without application identity | unchanged, no record | unchanged, no record |

Reason codes: `use_list_empty`, `not_in_use_list`, `agent_narrowed`, `cross_workspace`, `cross_org`,
`use_list_unavailable`, `agent_required` (embedded tool checks of an application with several registered agents).

Where it applies, for requests whose origin principal is an application's service principal:

- the proxy's LLM tool gate (keys like `search` or `mcp__<server>__<tool>`);
- the MCP gateway (`tools/list` and `tools/call` for `mcp__<server>__<tool>`);
- the embedded SDK (Python `rt.tool_call(...)`, Node `rt.toolCall(...)` and the model-call tool gate of a wrapped
  client), decided on the host from the signed bundle (see *Embedded SDK bundle*);
- the skills surface (`GET /api/runtime/skills`, SDK `rt.skills()`), decided on the control plane (see *Skills*).

## Rollout recipe

1. **Workspace → Connect → Applications → (application) → Use list.** The page lists, per tab, what is granted and
   what is available in the catalogs bound to this workspace.
2. Grant the tools, MCP servers and skills the application needs (**Grant**). Each grant is audited
   (`application_use_list_update`) and versioned; a concurrent edit answers `use_list_version_conflict`.
3. In the **Agents** tab, narrow agents that should see less (the multi-select only offers the application's entries).
4. Let it run in **Observe**. The *Observed* column shows how often each granted resource was seen in use; *Would
   have been denied* lists calls outside the list; *Unused grants* lists grants nothing used.
5. Pick **Enforce** in the mode dropdown: the line beside it says how many recent calls would have been withheld.
   Apply. To roll back, select **Observe** and apply.

The Tools and MCP gateway tables on the workspace Tools page show "used by N applications" for each resource.

## Examples

### A Python agent calling an MCP tool through the gateway

The application `support-bot` is granted the MCP server `github`; its agent `triager` is narrowed to it.

```python
import os
from mcp.client.streamable_http import streamablehttp_client
from mcp import ClientSession

url = f"{os.environ['CC_PROXY_URL']}/mcp/{os.environ['CC_WORKSPACE']}/github"
headers = {"X-CC-Token": os.environ["CC_TOKEN"]}  # the application's workspace token

async with streamablehttp_client(url, headers=headers) as (read, write, _):
    async with ClientSession(read, write) as session:
        await session.initialize()
        await session.call_tool("create_issue", {"title": "..."})  # key mcp__github__create_issue
```

`mcp__github__create_issue` matches the grant `mcp_server:github`, so it passes. Had the application only a grant on
`tool:search`, then in `observe` the call still passes and a `would_deny` record with `not_in_use_list` is written; in
`enforce` the gateway answers the call with the withheld notice.

### An LLM tool call through the proxy

```json
{"model": "claude-sonnet-4-5", "tools": [{"name": "search"}, {"name": "delete_repo"}], "messages": [...]}
```

With the list `{tool:search}`: `observe` forwards both tools unchanged and records `delete_repo` as
`would_deny / not_in_use_list`; `enforce` removes `delete_repo` from `tools` before the provider sees it and replaces
any `delete_repo` call in the reply with the notice.

## API

All routes are workspace-admin only (org admins pass), except `resource-use` which any member may read (counts only).

- `GET /api/w/{ws}/applications/{app}/use-list?days=7` → granted and available resources by kind with `seen` counts,
  `mode`, `version`, per-agent effective sets, `options` (the fixed mode set from Rust), `enforce_preview`.
- `PUT /api/w/{ws}/applications/{app}/use-list` `{expected_version, mode?, add?: [asset_id], remove?: [asset_id]}`.
- `GET /api/w/{ws}/applications/{app}/use-list/observed?days=7` → `used`, `unused_grants`, `would_deny`, `denied`.
- `PUT /api/w/{ws}/applications/{app}/agents/{agent}/use-list` `{expected_version, keep: ["kind:name", ...] | null}`.
- `GET /api/w/{ws}/resource-use` → `{used_by: {asset_id: n}}`.

## Storage

- Grants: `cc_catalog_grants` (existing; no new grant table).
- Per application: `cc_applications.use_list_mode` (`observe` | `enforce`, default `observe`), `use_list_agents`
  (narrowing), `use_list_version`.
- Observed use: `cc_application_use_minutes` (minute, workspace, application, tool key, verdict, reason, count):
  content-free, RLS `direct`, erased with the workspace's activity.

## When the use list cannot be read

If the host cannot read an application's use-list facts (database unreachable): in `observe` the use list is skipped
and calls proceed exactly as they would without it (logged at most once a minute, nothing recorded); in `enforce`
the call fails closed with reason `use_list_unavailable`. The mode used is the last one read; an application never
read successfully counts as `observe`. Rust takes the decision (`facts_unavailable` on the list).

The embedded bundle follows the same rule: the control plane compiles a list marked `facts_unavailable` only for an
application last stored in `enforce` (the host then withholds every tool, `use_list_unavailable`); in `observe` it
compiles no list and the host decides exactly as without one. A bundle that cannot be fetched at all is refused as
before (`policy_unavailable`): the SDK never runs a tool without a verdict.

## Embedded SDK bundle

When the credential that fetches the bundle (`GET /api/runtime/policy`) is an application's service principal, the
bundle (signed, per credential) carries the application's list in `body.use_list` (bundle contract `v` unchanged; the
field is optional, so a bundle of a credential that is not an application's is byte-identical to before):

```json
{"v": 1, "application": "app_…", "mode": "observe" | "enforce", "version": 7, "grants_version": 42,
 "config_version": 9, "facts_unavailable": false, "require_agent": false,
 "granted": ["<digest>", …], "agents": {"researcher": ["<digest>", …]}}
```

- `granted`: the counted grant ids (`tool:<name>`, `mcp_server:<name>`, `skill:<name>`) as the bundle's salted
  32-hex digests (`tool_digest(workspace, id)`): no resource name appears in a bundle, as for the tool verdicts.
- `agents`: per narrowed agent, its effective set (already intersected with the application's: it can only narrow).
  The host refuses a bundle whose agent set is not within `granted` (`invalid_bundle`).
- `version` / `grants_version`: the use-list and catalog versions; `config_version`: the application's configuration
  generation (see *Versioning and drift*).
- In `enforce` the bundle's tool gate is in force even without a tool registry.

On the host, Rust (`cc_embed::bundle::BundleDecider`, the same `cc_catalog::use_list::decide_facts` the proxy runs)
narrows each tool verdict after the existing one (any deny wins): `enforce` withholds a key off the list with its
reason; `observe` keeps the verdict and the `tool_decision` record carries `would_deny: <reason>` (and `agent` when one
was named). The SDKs carry no decision logic: they pass the agent id to the core.

**Per-agent narrowing.** `rt.tool_call(name, agent="researcher")` (Node: `rt.toolCall(name, {agent})`) decides with
that agent's list. Without `agent=`, the agent this runtime connected with `rt.connect(agent=...)` is used when it
connected exactly one named agent. When the application has **more than one registered agent** and a tool check still
names none, the bundle's `require_agent: true` makes Rust answer `agent_required`: withheld in `enforce`, a would-deny
record in `observe` (the call proceeds with the application's list). With one or no registered agent the application's
list applies. The model-call tool gate of a wrapped client decides with the application's list (no `agent_required`).

**SDK capability.** The SDK sends `X-CC-SDK-Caps: use_list` with every bundle request (Python and Node, from this
release). A request without it comes from an SDK that cannot apply the list: in `observe` the bundle omits
`use_list` (outcomes unchanged) and the application's use-list view shows the setup check
`sdk_too_old_to_report_would_deny`; in `enforce` the bundle request is refused **409 `sdk_too_old_for_use_list`**
(silently not enforcing would be a hole) and the setup check `sdk_too_old_for_use_list` is shown. The next request
from a capable SDK clears the check (`setup_checks` in `GET .../use-list`).

**Observed use.** The control plane counts the uploaded `execute` tool decisions of an application in
`cc_application_use_minutes` (`allow`, `deny` with a use-list reason, `would_deny`), so embedded calls show in
*Observed* and *Would have been denied* like proxy calls.

**Versioning and drift.** Every use-list change (grant, removal, mode, agent narrowing) bumps `use_list_version` and
the application's configuration generation (`cc_applications.version`). The application's settings use the same version for optimistic
concurrency, so a settings edit that was opened before a use-list change answers a version conflict and must be
reloaded (accepted trade-off). Agent presence compares each instance's
reported `config_version` with the application's, so an instance shows as not current until it refreshes: the SDK
takes `config_version` from each newly fetched bundle (at most the workspace's bundle TTL, 30-300 s) and reports it in
its next heartbeat. Until then the instance keeps deciding with the bundle it holds.

## Skills

Skills (assets of kind `skill`) are delivered to agents through one thin surface, gated by name with the same Rust
rule (`application_config` action `use_list_skills`):

- `GET /api/runtime/skills?agent=<id>` (runtime credential; Python `rt.skills(agent=None)`, Node `rt.skills(agent)`)
  answers the skills of the catalogs bound to the workspace:

```json
{"application_id": "app_…", "agent": "researcher", "mode": "observe",
 "versions": {"use_list": 7, "grants": 42},
 "skills": [{"name": "summarise", "verdict": "allow", "reason": null, "matched": "skill:summarise",
             "explanation": "…", "delivered": true, "asset_id": "asset_…", "description": "…"}],
 "withheld": 0, "would_deny": 1}
```

- `enforce`: only allowed skills are returned (`withheld` counts the rest). `observe`: every skill is returned and
  the ones `enforce` would withhold have `verdict: "would_deny"` with the reason.
- An agent id not registered on the application is refused (403 `agent_not_registered`); a credential that is not an
  application's gets 404 `application_not_registered`.
- Each answer is counted content-free in `cc_application_use_minutes` under the key `skill:<name>` (`allow`, `deny`,
  `would_deny`); the **Skills** tab shows a granted skill as *delivered N times*.

No proxy or MCP gateway path references a skill by name (skills reach a model only as prompt text, which the gates do
not parse as resources; A2A agent-card "skills" describe remote agents, not catalog skills), so this surface is the
skills gate.

## CapMesh-managed resources

When an organization follows a CapMesh registry ([capmesh-integration.md](capmesh-integration.md)), the capabilities
it brings in are ordinary catalog assets (ids `cm_...`) and are granted to applications exactly like any other
resource: an explicit grant on the use list. CapMesh never grants and never authorizes a call. What it adds is a
lifecycle fact per resource (`capabilities` in the list, keyed by grant id), decided by Rust after the scope checks:

| CapMesh state | observe | enforce |
|---|---|---|
| active | as before | as before |
| deprecated | allow, flagged `capability_deprecated` | allow, flagged |
| degraded / pending_approval | `would_deny` (`capability_degraded` / `capability_not_approved`) | deny |
| suspended / withdrawn / rejected / unknown | **deny** (`capability_suspended`, ...) | deny |
| registry unreachable past its staleness limit | skipped (a suspension recorded before stays a deny) | deny `capmesh_unavailable` |

A suspension is a kill switch, so it is denied in observe too, and for any key (granted or not). Resources without
CapMesh facts decide exactly as before. The use-list tabs show a CapMesh badge per managed resource and a clear
"Suspended in CapMesh" state. The embedded SDK bundle does not carry the CapMesh facts yet (phase 2).

## Limits

- "Seen in use" counts what the gates allowed: the proxy counts tools offered in a request, the MCP gateway the keys
  it allowed (listed and called), the embedded SDK the tool checks it uploaded, the skills surface the skills it
  delivered. It is a signal, not a per-call ledger.
- The skills gate controls what the control plane delivers; a skill text an application already holds locally is
  outside it.
- An embedded instance applies a use-list change when its bundle is refreshed (the bundle TTL), not instantly.
