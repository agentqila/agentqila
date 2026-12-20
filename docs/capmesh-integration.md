# CapMesh integration (phase 1)

AgentQila can follow a [CapMesh](../crates/cc-capmesh/tests/golden/VENDORED.json) registry. Capabilities that
are discovered, approved and evaluated in CapMesh (skills, MCP servers, tools) become AgentQila catalog assets,
and their CapMesh lifecycle narrows the application use lists. CapMesh is **not** a dependency: without a configured
registry nothing changes. CapMesh **never authorizes a call**: AgentQila authorizes every call with its own
decision (grants, bindings, governance, the use list); a CapMesh answer can only narrow it (any deny wins).

The contract is CapMesh's `docs/rust-rewrite/CC-INTEGRATION.md` (contract 1). Its pure mapping code is vendored as
`crates/cc-capmesh` (provenance in `tests/golden/VENDORED.json`; every CapMesh golden vector is replayed by
`cargo test -p cc-capmesh`).

## What you get

- **Account > Capabilities (CapMesh)** (shared mode, org admins): the registry settings, a status panel (generation,
  last sync, freshness badge, breaker, counts, last error code) and the capability table (name, kind, version, CapMesh
  status as shape + colour + text, evaluation score and last run, source, and how many applications have it on their use
  list, with links to those applications).
- **Department view**: `GET /api/account/departments/{department_id}/capmesh/capabilities` shows a department
  administrator only the capabilities of the namespaces mapped to their department.
- **Application use-list tabs**: a CapMesh badge on every managed resource and a clear "Suspended in CapMesh" state.
- **Use-list verdicts** that follow CapMesh within one registry generation (table below).

## Configure

1. Have CapMesh mint a **reader** key for AgentQila (`capmesh keys create --principal cc-sync --kind service
   --key-org <org> --role reader:<org> --out cc.key`). Keep it in a file or an environment variable of the dashboard.
2. In Account > Capabilities (CapMesh), set:
   - **Registry URL**: CapMesh's REST base URL. It passes the outbound guard (http/https, never link-local or a cloud
     metadata name; in shared mode never a loopback or private address). A CapMesh **sidecar** on the same host
     (contract section f) needs `CC_CAPMESH_ALLOW_LOOPBACK=1` in the dashboard environment (loopback literals and
     `localhost` only).
   - **Token reference**: `env:NAME` or `file:/path`. A token value is refused; the value is read only when a sync
     calls CapMesh and is never stored, returned, logged or audited.
   - **CapMesh organization** whose capabilities this organization consumes (others are skipped).
   - **Poll interval** and **staleness limit** (dropdowns; the fixed sets come from Rust).
   - **Namespace mapping**: each CapMesh namespace (a department's registry boundary) to the catalog namespace that
     holds its capabilities, and optionally the department. Unmapped namespaces are skipped (counted, never guessed).
   - **Enabled**, and optionally **Allow degraded** (degraded capabilities are then allowed, flagged).
3. Press **Sync now**, or let the worker follow the registry.

API (all 404 outside shared mode; org admins, `config`):

| Route | What |
|---|---|
| `GET /api/account/capmesh` | `{registry, options}`; the token only as its reference |
| `PUT /api/account/capmesh` | `{expected_version?, url, token_ref, capmesh_org, interval_s, max_stale_s, enabled, allow_degraded, mappings}`; 409 on a stale version |
| `POST /api/account/capmesh/sync` | run now: `{outcome, mode: snapshot\|feed, generation, changed, applications_bumped, ...}` |
| `GET /api/account/capmesh/status` | per registry: generation, last sync, freshness, breaker, failures, counts, last error code |
| `GET /api/account/capmesh/capabilities` | the capability table with `used_by` |
| `GET /api/account/capmesh/capabilities/{asset_id}/used-by` | the applications whose use list has it |
| `GET /api/account/departments/{department_id}/capmesh/capabilities` | `read`; org admins, or that department's administrator (`delegated.department.view`) |

## Data flow

```text
CapMesh                                   AgentQila (dashboard, shared mode)
-------                                   -----------------------------------------
GET /v1/snapshot  ----------------------> capmesh_sync: every version + its manifest kind/protocol
GET .../versions/{v}, .../health                |
                                                v
                                          Rust host_map (cc_catalog::capmesh_host)
                                            -> cc_capmesh::asset::asset_for per tracked version
                                            -> asset id cm_<sha256 prefix>, kind skill|mcp_server|tool,
                                               namespace from the mapping, governance status, verdict
                                                |
                                                v
                                          cc_assets (cm_... rows)  +  cc_capmesh_assets (provenance)
GET /v1/changes?since=&wait= (long-poll)        |
   status_changed / withdrawn / published -> Rust host_feed_apply (cc_capmesh::asset::feed_apply)
   anything else (hidden, resync, new)   -> re-read the snapshot
                                                |
                                                v
                                          state changed -> bump use_list_version / version of every
                                          application holding the asset + withdraw (every replica drops
                                          its cached use list)
                                                |
                                                v
Proxy / MCP gateway / skills gate:  use_list_store.load_for_principal -> UseList{..., capabilities}
                                    -> Rust use_list::decide_facts (CapMesh verdict, deny wins)
```

The tracked version of a capability is the highest version that is not withdrawn or rejected (else the highest). A
capability that disappears from CapMesh becomes `unknown` (a hard deny), never a silent allow. Agents (`a2a`) are not
use-list resources and are skipped with `kind_not_in_use_list`.

## What is enforced and what is informational

| CapMesh state | observe | enforce | reason |
|---|---|---|---|
| active | allow | allow | |
| deprecated | allow (flag) | allow (flag) | `capability_deprecated` |
| degraded | would_deny | deny | `capability_degraded` (allow + flag with Allow degraded) |
| pending_approval | would_deny | deny | `capability_not_approved` |
| suspended | **deny** | deny | `capability_suspended` |
| withdrawn / rejected | **deny** | deny | `capability_withdrawn` / `capability_rejected` |
| unknown to CapMesh | **deny** | deny | `capability_unknown` |

- Hard denies are a kill switch: denied in observe and enforce, for any key that falls under the resource
  (`mcp__<server>__<tool>`, the tool name, the skill name), granted or not.
- Enforced: the proxy tool gate, the MCP gateway and the skills gate (they load the use list through the store).
- Informational: the evaluation summary, the CapMesh version and digest, the status panel.
- Not yet carried: the embedded SDK bundle (`body.use_list.capabilities` is phase 2); an embedded runtime keeps
  deciding with its bundle until then.

## Security model

- **CapMesh never authorizes execution.** Its facts enter the Rust use-list decision as narrowing facts only; the
  existing gate decides first and its deny always wins.
- **Credentials by reference.** Only `env:` / `file:` references are stored (`cc_capmesh_registries.token_ref`, with a
  CHECK constraint). The value is read per sync, sent only as the `Authorization` header to the configured registry,
  and never returned, logged or audited. CapMesh holds no AgentQila secret.
- **Outbound guard.** The URL is checked when saved and the address is re-validated at connect time (the pinned
  opener; no redirects, no environment proxy).
- **Content-free audit.** `capmesh_registry_put` (field names, counts, version) and `capmesh_sync` (outcome, mode,
  generation, counts, error code). No URL credentials, token, or capability names.
- **Tenancy.** Both tables are RLS class `org` (`org_id` on every row). A workspace data erase keeps them
  (organization configuration).

## Failure behaviour (fail closed)

| Situation | Behaviour |
|---|---|
| CapMesh unreachable, within the staleness limit | last good state stays in force; status shows the error code and failures |
| unreachable past the staleness limit | enforce: `capmesh_unavailable` (deny); observe: the CapMesh check is skipped |
| suspended before the outage | stays denied |
| 5 consecutive failures | breaker opens for 5 minutes (status `unavailable`); backoff doubles from the interval, capped at 15 minutes |
| feed answers resync / hidden / an unknown version | the snapshot is re-read; the previous state stays until it succeeds |

## Troubleshooting

| Status / error code | Meaning | Fix |
|---|---|---|
| `token_unavailable` | the reference resolves to nothing | set the environment variable in the dashboard's environment or fix the file path |
| `capmesh_denied` | CapMesh refused the key (401/403) | mint a reader key for the CapMesh organization |
| `capmesh_unreachable` | no connection | check the URL; a sidecar on loopback needs `CC_CAPMESH_ALLOW_LOOPBACK=1` |
| `capmesh_url_refused` | the outbound guard refused the URL | use a routable https URL (or the sidecar opt-in) |
| `unmapped_namespace` in the skipped counts | a CapMesh namespace has no mapping | add a namespace mapping |
| `refused` count > 0 | a capability name clashes with an existing asset of another kind or an MCP gateway server | rename in CapMesh or remove the clash |

## Deployment

1. Build and install the native core (it carries `capmesh_adapter`), restart the dashboard (the worker starts in shared
   mode with a writable database; `CC_CAPMESH_WORKER=0` disables it).
2. The schema is additive and idempotent (`catalog_store.ensure_schema`).
3. The proxy and MCP gateway pick the CapMesh facts up through the use list they already load: restart them with the
   new core so their Rust decision knows the `capabilities` facts.

## Demo

`scripts/capmesh_cc_demo.py` runs the whole loop against a real `capmesh-serve`; the transcript is in
[capmesh-integration-demo.md](capmesh-integration-demo.md).
