# Context catalog API

The endpoints behind the Context catalog page: the level picker, the roll-up of the levels below, policy rules, locks and
exceptions, and the two registry writes (withhold a shadow name, retire an unused agent). Any client can call them; the
dashboard is one client.

Everything computed here is computed by the Rust core (`cc-catalog`: `level_view`, `policy_model`, `usage_registry`). The
Python routes read facts, ask Rust, store rows and write the audit trail. A test (`python/tests/test_catalog_api_docs.py`)
fails when a route of this module is missing from this page.

## Conventions

- Base URL: the dashboard, port 8741 by default. Send the dashboard token as `Authorization: Bearer <token>` (or sign in
  with the dashboard session cookie).
- Bodies are JSON and need `Content-Type: application/json`. Errors are `{"error": "<code or sentence>"}`; refusals decided
  by Rust also carry `"text"`, a sentence for people.
- Node ids come from `GET /api/catalog/levels`: `org_...`, `cat_...`, `ns_...`. Asset ids are `asset_...`.
- **Read** routes need the `read` permission and return only what the caller may see (a schema the caller may not read is
  not counted). **Admin** routes need the `config` permission, and also `manage` on the node or asset's schema; they are
  written to the audit log (`GET /api/audit`) with the actor and the target.
- Levels: the hierarchy is Organization, Catalog, Namespace, Asset.

| Method and path | Who | What |
|---|---|---|
| `GET /api/catalog/levels` | read | The level picker: levels, nodes, counts |
| `GET /api/catalog/registry` | read | What my agents use (extended: `node`) |
| `GET /api/catalog/health` | read | The catalog health strip (extended: `node`) |
| `GET /api/catalog/rollup` | read | "Rolled up from below": one row per child |
| `GET /api/catalog/assets/{asset_id}/effective-policy` | read | Settings with Rule and lock (extended) |
| `GET /api/catalog/policy-locks` | read | Locks set on a node |
| `PUT /api/admin/catalog/policy-locks` | admin | Set a lock |
| `DELETE /api/admin/catalog/policy-locks` | admin | Remove a lock |
| `POST /api/policy/exceptions` | read | Request an exception |
| `GET /api/policy/exceptions` | read | List exceptions |
| `POST /api/policy/exceptions/{exception_id}/approve` | admin | Approve a pending request |
| `POST /api/policy/exceptions/{exception_id}/deny` | admin | Deny a pending request |
| `POST /api/policy/exceptions/{exception_id}/revoke` | admin | Revoke an approved exception |
| `POST /api/admin/catalog/registry/withhold` | admin | Withhold a shadow tool or MCP server |
| `DELETE /api/admin/catalog/registry/withhold/{asset_id}` | admin | Release a withheld name |
| `DELETE /api/admin/catalog/registry/agents/{asset_id}` | admin | Retire an unused agent |

## Level picker

### `GET /api/catalog/levels`

Query: `node` (optional): the node to mark as selected. An unknown or absent node selects the organization (`found` is then
`false` for an unknown one).

```json
{
  "ok": true,
  "mode": "shared",
  "selected": "cat_1a2b",
  "default": "org_default",
  "found": true,
  "path": [{"id": "org_default", "name": "Acme", "level": "org"}, {"id": "cat_1a2b", "name": "Finance", "level": "catalog"}],
  "levels": [
    {"level": "org", "label": "Organization", "nodes": [
      {"id": "org_default", "name": "Acme", "level": "org", "parent": null, "assets": 12, "namespaces": 3,
       "readable": true, "subtitle": "12 assets in 3 namespaces"}]},
    {"level": "catalog", "label": "Catalog", "nodes": [
      {"id": "cat_1a2b", "name": "Finance", "level": "catalog", "parent": "org_default", "assets": 7, "namespaces": 2,
       "readable": true, "subtitle": "7 assets in 2 namespaces"}]},
    {"level": "namespace", "label": "Namespace", "nodes": [
      {"id": "ns_9f", "name": "Payroll", "level": "namespace", "parent": "cat_1a2b", "assets": 5, "namespaces": 1,
       "readable": true, "subtitle": "5 assets"}]}
  ]
}
```

`subtitle` is worded by Rust: "12 assets in 3 namespaces", "1 asset in 1 namespace", "No assets in 2 namespaces",
"No assets yet", or "Browse only" for a namespace the caller may see by name but not read. Counts cover only the namespaces
the caller may read.

### Scoping the registry and the health strip: `node`

`GET /api/catalog/registry?node=<id>` and `GET /api/catalog/health?node=<id>` narrow the answer to the registrations under
that node. Other parameters are unchanged (`kind` for the registry).

- `node` absent or the organization: today's answer.
- `node` a catalog or namespace: only registrations under it. A name seen in traffic that nobody registered belongs to no
  catalog, so shadow rows are left out, the answer carries `"attributed_only": true` and the **Shadow tools** tile is
  `recorded: false`.
- An unknown or invisible node is `404 {"error": "no such node"}`; a malformed id is `400 {"error": "invalid node"}`.

```
GET /api/catalog/health?node=cat_1a2b
{"ok": true, "node": "cat_1a2b", "attributed_only": true, "tiles": [...], "filter_counts": {...}, ...}
```

## Rolled up from below

### `GET /api/catalog/rollup`

Query: `node` (default: the organization). One row per child of the node: catalogs under the organization, namespaces under a
catalog, assets under a namespace (`child_level`). Rows are sorted worst first.

```json
{
  "ok": true,
  "node": {"id": "org_default", "name": "Acme", "level": "org"},
  "child_level": "catalog",
  "window_days": 30,
  "rows": [
    {"id": "cat_1a2b", "name": "Finance", "level": "catalog", "assets": 8, "namespaces": 2,
     "subtitle": "8 assets in 2 namespaces",
     "tiles": [{"key": "owned", "label": "Owned", "recorded": true, "num": 4, "den": 8, "pct": 50.0},
               {"key": "classified", "label": "Classified", "recorded": true, "num": 6, "den": 8, "pct": 75.0},
               {"key": "under_policy", "label": "Under a policy", "recorded": true, "num": 8, "den": 8, "pct": 100.0},
               {"key": "used_30d", "label": "Used in 30 days", "recorded": true, "num": 7, "den": 8, "pct": 87.5}],
     "severity": "medium",
     "impact": {"failing_assets": 5, "assets": 8, "calls": 1204, "cost_usd": 3.2,
                "summary": "5 of 8 assets need attention · 1,204 calls in 30 days"}}
  ],
  "unattributed": {"shadow": 3, "traffic": true, "note": "Names seen in traffic that nobody registered belong to no catalog, so they are counted only at the organization."}
}
```

- `severity` (from the lowest recorded percentage of the four tiles): `none` (nothing registered), `unknown` (registered, but
  no tile could be read, for example before the governance migration), `ok` (100%), `low`
  (80 to under 100), `medium` (50 to under 80), `high` (under 50). For an asset row it is the number of failing measures:
  `ok` (0), `low` (1), `medium` (2), `high` (3 or more), and the row lists them in `failing`.
- `impact`: assets failing at least one measure, the calls and the known cost they carry in the window. `cost_usd` is
  `null` when none of it could be priced.
- A caller who may not see traffic gets `used_30d` as `recorded: false` and it is not counted as a failure.

## Policy

### `GET /api/catalog/assets/{asset_id}/effective-policy`

Existing route, extended. Each setting now carries `rule` (Rust's sentence for the value) and a real `lock`; the answer
also lists the open `exceptions` of the asset.

```json
{
  "asset": {"id": "asset_ab12", "kind": "tool", "name": "Bash"},
  "governance_available": true,
  "note": "A lock is set on the organization, a catalog or a namespace. ...",
  "settings": [
    {"key": "owner", "label": "Owner", "value": "ana", "rule": "ana is accountable for it.",
     "set_by": {"kind": "asset", "actor": "root", "at_s": 1764000000},
     "lock": {"state": "set", "mandatory": false, "overridable_to": "namespace", "node": "cat_1a2b", "node_name": "Finance",
              "level": "catalog", "text": "Set by the catalog Finance: it may be overridden down to the namespace."}},
    {"key": "risk_class", "label": "Classification (risk class)", "value": null,
     "rule": "Not classified: it is treated as high risk until someone classifies it.", "set_by": {"kind": "default"},
     "lock": {"state": "none", "mandatory": false, "overridable_to": null, "text": "No lock: it may be changed on the asset itself."}}
  ],
  "exceptions": [{"id": "pex_0011223344556677", "key": "owner", "status": "pending", "state": "pending", "days_left": 14}]
}
```

`lock.state` is `none`, `set` or `not_applicable` (your own access is not lockable). The most restrictive lock on the path
from the asset up to the organization applies: a mandatory lock beats an overridable one; among overridable locks the one that
stops overriding at the highest level wins. A governance edit (`PATCH /api/admin/catalog/assets/{asset_id}/governance`) that
changes a locked setting is refused `409 {"error": "policy_locked"}` unless an approved, unexpired exception covers the setting.

### `GET /api/catalog/policy-locks`

Query: `node` (optional). The locks set on that node, or on every node the caller can see.

```json
{"locks": [{"node_id": "cat_1a2b", "node_name": "Finance", "key": "owner", "mandatory": false,
            "overridable_to": "namespace", "set_by": "root", "set_s": 1764000000}],
 "keys": [{"key": "governance_status", "label": "Approval"}, {"key": "owner", "label": "Owner"}],
 "levels": [{"level": "catalog", "label": "Catalog"}, {"level": "namespace", "label": "Namespace"}, {"level": "asset", "label": "Asset"}]}
```

`keys` and `levels` are the fixed sets a lock can use: render them as dropdowns.

### `PUT /api/admin/catalog/policy-locks`

Set (or replace) the lock of one setting on a node. Needs `manage` on the node.

```
PUT /api/admin/catalog/policy-locks
{"node_id": "cat_1a2b", "key": "owner", "mandatory": false, "overridable_to": "namespace"}
-> 200 {"ok": true, "lock": {"node_id": "cat_1a2b", "key": "owner", "mandatory": false, "overridable_to": "namespace"}}
```

Mandatory: `{"node_id": "org_default", "key": "risk_class", "mandatory": true}`. Exactly one of `mandatory: true` or an
`overridable_to` strictly below the node's own level (`catalog`, `namespace` or `asset`). Refusals: `400` with a Rust
code (`invalid_key`, `invalid_node`, `lock_needs_mode`, `mandatory_has_no_override_level`, `override_level_not_below_node`,
`invalid_override_level`) and a `text`; `404` for an unknown node; `403` without manage on the node. Audit action
`policy_lock_set`.

### `DELETE /api/admin/catalog/policy-locks?node_id=cat_1a2b&key=owner`

Remove the lock. `200 {"ok": true}`; `404 {"error": "no such lock"}`. Audit action `policy_lock_delete`.

### `POST /api/policy/exceptions`

Request an exception to a locked setting of one asset. Any caller who can read the asset may ask.

```
POST /api/policy/exceptions
{"asset_id": "asset_ab12", "key": "owner", "reason": "Handover to the new team is in progress", "expires_s": 1767000000}
-> 200 {"ok": true, "exception": {"id": "pex_0011223344556677", "asset_id": "asset_ab12", "key": "owner",
        "reason": "...", "requested_by": "ana", "requested_s": 1764400000, "expires_s": 1767000000,
        "status": "pending", "state": "pending"}}
```

Rules (Rust): `key` is one of the lockable settings; `reason` is required (at most 500 characters); `expires_s` (epoch seconds)
is required, in the future and at most 365 days ahead. Refusals: `400` with `invalid_key`, `reason_required`,
`reason_too_long`, `expires_required`, `expires_in_past`, `expires_too_far` and a `text`; `404` when the asset does not exist
or is not visible. Audit action `policy_exception_request`.

### `GET /api/policy/exceptions`

Query: `asset_id`, `status` (`pending`, `approved`, `denied`, `revoked`), both optional. An admin sees every request; anyone
else sees their own (`scope` says which).

```json
{"scope": "all", "exceptions": [{"id": "pex_0011223344556677", "asset_id": "asset_ab12", "key": "owner", "label": "Owner",
  "reason": "...", "requested_by": "ana", "requested_s": 1764400000, "expires_s": 1767000000, "status": "approved",
  "state": "approved", "days_left": 14, "decided_by": "root", "decided_s": 1764500000, "decision_note": "ok"}]}
```

`state` is the effective state: an approved or pending request past `expires_s` is `expired`. `days_left` is `null` once
it is no longer open.

### `POST /api/policy/exceptions/{exception_id}/approve`, `/deny`, `/revoke`

Admin only, and `manage` on the asset's schema. Optional body `{"note": "text"}`. `approve` and `deny` need a `pending`
request; `revoke` needs an `approved`, unexpired one.

```
POST /api/policy/exceptions/pex_0011223344556677/approve
{"note": "Approved until the handover ends"}
-> 200 {"ok": true, "exception": {"id": "pex_0011223344556677", "status": "approved", "decided_by": "root", ...}}
```

Refusals: `409` with `not_pending`, `not_approved`, `expired` or `self_approval` (in shared mode you cannot decide your own
request; on a single-user local install you can) and a `text`; `404` for an unknown exception. Audit actions
`policy_exception_approve`, `policy_exception_deny`, `policy_exception_revoke`.

## Registry writes

Both are reached from the buttons on "What my agents use" and need the admin role.

### `POST /api/admin/catalog/registry/withhold`

Withhold one unregistered tool or MCP server by name. The name is registered as **quarantined** in a namespace you manage,
so the gate refuses it and the registry shows it as Withheld. Only a `shadow` row of kind `tool` or `mcp_server` qualifies
(Rust decides from the same rows as the registry).

```
POST /api/admin/catalog/registry/withhold
{"kind": "tool", "name": "mystery_tool", "reason": "Not reviewed", "namespace_id": "ns_9f"}
-> 200 {"ok": true, "asset_id": "asset_ab12"}
```

Registering a tool withdraws access on the proxies, so when it did, the answer also carries `replicas` (`{"acked": n, "pending": m}`)
like every other registration write.

`namespace_id` is optional (default: the schema the registry names in `register_namespace`). Refusals: `409` with
`not_shadow` or `kind_not_withholdable` (agents are not gated by name); `400` for a bad name; `409
governance_not_migrated` before the governance migration. Audit action `tool_withhold`.

### `DELETE /api/admin/catalog/registry/withhold/{asset_id}`

Reverse a withhold: the quarantined registration is removed and the name is shadow again. `409 not_withheld` when the
registration is not quarantined; `404` for an unknown registration. Audit action `tool_unwithhold`.

### `DELETE /api/admin/catalog/registry/agents/{asset_id}`

Retire a registered agent that nothing called in the last 30 days. Its registration is removed (register it again to undo).

```
DELETE /api/admin/catalog/registry/agents/asset_cd34
-> 200 {"ok": true}
```

Refusals: `409 not_unused` when it was called in the window (or its usage is not visible to you); `404` for an unknown asset
or one that is not an agent. Audit action `agent_retire`.
