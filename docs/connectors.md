# Connectors: mirror Databricks Unity Catalog into AgentQila

This page covers the **Databricks connector** of a **shared install** (`CC_INSTALL_MODE=shared`). In local mode the
connector routes do not exist (they answer 404). A connector copies the *structure and permissions* of a Unity
Catalog metastore into a read-only catalog in AgentQila (AQ), so the catalog shows who Databricks lets see
which securable while Unity Catalog stays the source of truth. Nothing here has been run against a real Databricks
workspace yet: see the [live check list](#live-check-list-run-once-a-databricks-workspace-exists).

> **What takes effect.** Both kinds of mirrored grant are enforced, inside a workspace the connector's catalog is
> bound to. The **schema-level `browse`** (owner, `MANAGE`, `BROWSE`) shows the schema and its metadata. The
> **per-object `read`** (`SELECT`, `READ VOLUME`, `EXECUTE`, `ALL PRIVILEGES`, with the USE privileges) is an
> asset-scoped grant (cc-catalog contract 5): it opens exactly that table, view, volume, function or registered model
> in the Catalog Explorer (its page, its row in the schema's asset list, search) and shows its schema and catalog by
> name only. It never opens the schema as a whole: no sibling asset, no runs or spend of the schema, and every
> decision on the schema, catalog or organization is what it was without the grant. AQ shows metadata only; it serves
> no table data.

## What the mirror does, and never does

Does:

- Reads catalogs, schemas, tables, views, volumes, functions and registered models of one workspace's metastore,
  with each securable's **owner, comment, grants and tags**, over the Unity Catalog REST API.
- Writes them into one AQ catalog per connector (id `cat_src_dbx_<12 hex>`, named like the connector): each Unity
  Catalog schema becomes a AQ namespace named `<uc_catalog>.<uc_schema>`; tables, views, volumes and registered
  models and functions become `dataset` assets (a registered model also carries the label `model`, a function the
  label `uc:function`). A Unity Catalog catalog is not a AQ node.
- **Mirrored functions are not LLM tools.** They are never `tool` assets, never appear in the tool registry
  (`/api/account/tools`) and never change what tool filtering allows or withholds; a Unity Catalog function named like
  a tool an agent calls leaves that tool's verdict as it was.
- Turns Databricks grants into AQ grants (`granted_by = 'connector:<id>'`) for the principals it can match to a AQ
  principal, and Unity Catalog tags into AQ labels.
- Runs every `sync_interval_s` (default 300, 60 to 86400) and on demand (**Sync now**), and records every run.

Never:

- Write to Databricks. It only issues GET requests, plus the OAuth token POST. No SQL warehouse, no
  `information_schema`, no table data, no row content.
- Grant more than Databricks does. It never produces `content` or `manage`; see the [mapping](#privilege-mapping).
  A stale or failed mirror leaves access as it was; a successful one can only remove or add what Databricks says.
- Guess who someone is. Principals match by identity-provider object id only, never by name or e-mail.
- Let anyone edit the mirror by hand: see [hand edits](#hand-edits-are-refused).

## 1. Databricks: a service principal with OAuth M2M

1. In Databricks create a **service principal** and add it to the workspace the connector will read.
2. On the service principal, **Secrets** > *Generate secret*. Copy the **client id** (the application id) and the
   **secret** now; Databricks shows the secret once. AQ exchanges the client id and secret for an access token on
   each sync (cached until 60 seconds before it expires).
3. Hold the secret on the AQ dashboard host, in one of two forms (nothing else is accepted):
   - an environment variable whose name starts with `CC_DBX_`, for example `CC_DBX_LAKE`, referenced as
     `env:CC_DBX_LAKE`; or
   - a file inside the directory named by `CC_CONNECTOR_SECRETS_DIR`, referenced as `file:<path>` (symlinks are
     resolved and the real path must stay inside the directory).

   The secret is never entered in the dashboard, never stored in the database, never logged, returned or audited:
   the database holds only the reference. A request that carries a secret value is refused.
4. In AQ: Account console > **Connectors** > create (or `POST /api/account/connectors`; org admins only). Fields:
   **name**; **host** (an `https://` workspace URL such as `https://adb-1234567890.1.azuredatabricks.net`, no path,
   credentials or query); **client id**; **client secret reference**; optional **sync interval** (60 to 86400 s,
   default 300) and **sync deadline** (60 to 7200 s, default 1800).

### What the connector calls (and so what the service principal must be allowed to do)

All calls carry the service principal's bearer token (OAuth scope `all-apis`):

| Purpose | Call |
|---|---|
| Token | `POST {host}/oidc/v1/token` (client credentials, HTTP Basic with client id and secret) |
| Identity | `GET /api/2.0/preview/scim/v2/Users`, `/Groups`, `/ServicePrincipals` (paged with `startIndex` and `count`) |
| Securables | `GET /api/2.1/unity-catalog/catalogs`, then per catalog `/schemas`, then per schema `/tables`, `/volumes`, `/functions`, `/models` (`max_results=1000`, `page_token`) |
| Grants | `GET /api/2.1/unity-catalog/permissions/{type}/{full_name}` for type `catalog`, `schema`, `table`, `volume` or `function` (a view is read as a table, a registered model as a function) |
| Tags | `GET /api/2.1/unity-catalog/entity-tag-assignments/{entity}/{full_name}/tags` for entity `catalogs`, `schemas`, `tables` or `volumes` (functions and registered models: no tag call, so no labels) |

So the service principal must be able to **list** the securables it should mirror and **read the permissions and
tags** of each, plus read SCIM users, groups and service principals. The list calls return only what the principal
can see, so a securable it cannot see is simply not mirrored. Reading a securable's permissions is typically limited
to its owner or a holder of `MANAGE`; a permissions call the principal is refused answers 403, which **fails the
whole sync** (`http_403`, status `stale`, nothing written) instead of mirroring part of a securable.

**The exact Unity Catalog privileges** (for example `USE CATALOG`, `USE SCHEMA`, `BROWSE`, `MANAGE` or ownership on
the catalogs to mirror, and the workspace role SCIM needs) that make every one of those calls succeed have **not been
confirmed against a workspace**. Confirm them in the live check and record the answer here. Prefer the least privilege
that makes the sync succeed; never grant `SELECT`, the mirror does not read data.

## 2. Entra: provision to both AQ and Databricks

Matching is by **object id**: the SCIM `externalId` Databricks holds for a user or group must equal the `external_id`
AQ holds for the same person or group. With Microsoft Entra that is the Entra `objectId`, so provision the **same
users and groups** from the same Entra tenant to both:

1. To AQ: [identity.md](identity.md#3-provisioning-scim) (`objectId` to `externalId`). Configure the identity
   provider in AQ first: its provider name is the `source` of the principals SCIM creates, and the connector only
   matches principals from that source (a deployment without SSO and SCIM matches nobody).
2. To Databricks: an Entra enterprise application with automatic provisioning to the workspace (or account-level
   SCIM), mapping `objectId` to `externalId` for users and groups. Without `externalId` on the Databricks side nobody
   matches.
3. Provision the groups to both with the same members (see [known limits](#known-limits)).

A Databricks service principal matches the AQ service principal whose `external_id` equals its `applicationId`.

## What is mirrored, and how a grant becomes a AQ grant

Each securable's grants are read in Databricks' spelling. The translation runs in Rust (`crates/cc-identity`,
`uc_translate_grants`) and is **fail closed**: only the privileges below map, matched exactly (`READ VOLUME` and
`READ_VOLUME` both); everything else gives nothing.

### Privilege mapping

| Databricks | AQ grant | Where it lands |
|---|---|---|
| owner of the securable, `MANAGE`, `BROWSE` | `browse` (see that it exists: metadata, not data) | the securable; held on a catalog, on each schema of that catalog |
| `SELECT` | `read` | tables and views |
| `READ VOLUME` | `read` | volumes |
| `EXECUTE` | `read` | functions and registered models |
| `ALL PRIVILEGES` | `read` | all five leaf kinds |
| `CREATE ...`, `MODIFY`, `APPLY TAG`, `USE CATALOG` or `USE SCHEMA` alone, anything else | nothing | |

Rules that keep this from ever being wider than Databricks:

- **The mirror never grants `manage` or `content`.** Connector catalogs are read-only in AQ, so `manage` has no use
  there. Cost: a Databricks owner or `MANAGE` holder sees only metadata in AQ until they also hold a read privilege in
  Databricks.
- **`read` lands only on leaf securables** (tables, views, volumes, functions, registered models), never on a schema
  (a schema-level `read` would cover every asset kind in it, wider than the Databricks privilege). A `SELECT`,
  `READ VOLUME`, `EXECUTE` or `ALL PRIVILEGES` held on a schema or catalog is expanded onto each leaf of the matching
  kind under it. Each leaf `read` is decided on that asset alone (see the note at the top): it opens that object
  and names its schema, nothing more.
- **Every `read` needs the parents' use privileges, held by the same principal:** `USE CATALOG` on the leaf's catalog
  and `USE SCHEMA` on its schema (each directly, inherited from the catalog, or through `ALL PRIVILEGES`). A member
  does not borrow its group's `USE`; that can hide access Databricks would give, never add any.
- A principal's grants on a node from every source combine to the highest.
- Only securable types `catalog`, `schema`, `table`, `view`, `volume`, `function` and `registered_model` translate.
  External locations, storage credentials, connections, shares and the metastore are ignored.
- **Tags** become AQ labels: the key, or `key=value` when there is a value, lower-cased, matching
  `[a-z0-9_.:=-]{1,64}` (anything else is dropped; a key containing `=` gives nothing). A catalog's tags land on each
  of its schemas. Labels never restrict access in this release, so a dropped tag cannot widen anything.
- **Row filters and column masks** need no handling: AQ never serves table data. Data access (a later release) goes
  to Databricks under the user's own identity, where they apply.

### Unmatched principals

A Databricks principal gets no grant in AQ unless it matches exactly one active AQ principal of the same kind. The
Connectors page lists each unmatched principal with its kind, the number of grant entries it held, and a reason:

| Reason | Meaning |
|---|---|
| `no_cc_principal` | no AQ principal has that object id |
| `other_source` | a AQ principal has it, but not from the configured identity provider (only that source may claim an id) |
| `no_external_id` | SCIM gave Databricks no `externalId` for it |
| `inactive` | SCIM `active` is not true for the user or service principal (a missing `active` counts as inactive) |
| `ambiguous` | one name for two kinds, one id on two Databricks principals, or one id on two AQ principals |
| `kind_mismatch` | the AQ principal with that id is another kind (a user where Databricks has a group, or the reverse) |
| `disabled` | the matching AQ principal is disabled |
| `not_in_scim` | a principal named in a grant that SCIM did not return (for example a built-in group) |

## Freshness, budgets and failure states

- **Freshness.** Each connector shows its last good sync, next sync, and whether one is running; mirrored nodes carry
  a mirror time in the Catalog Explorer. A background task in the dashboard process runs due connectors one at a time
  (jittered start). **Sync now** (`POST /api/account/connectors/{id}/sync`) runs one immediately; the request stays
  open for the whole sync (up to the connector's `sync_deadline_s`), so a client calling it needs a timeout at least
  that long. A disabled connector is not synced by hand (409 `disabled`); enable it first.
- **One write.** A sync reads everything from Databricks first, with no database transaction open, then writes the
  difference (adds, changes, removes) in one short transaction and bumps the catalog version once. When a grant was
  removed or lowered, or a node disappeared, cached access is withdrawn and the sync waits for the proxy replicas to
  acknowledge.
- **Budgets per sync.** 100 000 securables, 100 000 SCIM resources, 250 000 HTTP requests, 2 000 000 privilege
  assignments plus tag rows, and a wall-clock deadline (`sync_deadline_s`, default 1800, at most 7200). Each call has
  a 10 second total timeout. Exceeding a count budget is `too_large`, the deadline `timeout`: nothing is written.
- **Statuses:** `never` (not yet synced), `ok`, `stale`, `error`.
  - `stale`: Databricks could not be read (HTTP error such as `http_503` or `http_403`, `timeout`, `network`,
    redirect, `malformed` answer, `too_large`). The **last mirror stays exactly as it was**, access does not change,
    the last good sync time is kept, and the run records the error code.
  - `error`: the token endpoint rejected the client (`auth_failed`) or the secret reference does not resolve
    (`no_secret`). Fix the service principal or the reference; the mirror is untouched, as for `stale`.
  - A failed sync never changes access; the source still decides access to data.
- **Left out, not failed.** A securable AQ cannot hold (an unrepresentable name, two securables with one full name)
  is skipped and counted on the run; leaving one out can only hide
  access. A 404 from the tags endpoint means tags are unavailable there: no labels on that securable, counted as
  `tags_unavailable`, and the sync still succeeds.
- **Runs.** The newest 200 runs per connector are kept (`GET /api/account/connectors/{id}/runs`): outcome, error code,
  counts added/changed/removed for nodes, grants and labels, skipped count, and notes such as
  `tags_unavailable=3,duplicate_name=2`.
- A securable deleted in Databricks is removed, with its grants, at the next good sync.

## Hand edits are refused

A mirrored catalog, and its namespaces, assets and grants, belong to the connector. Creating, renaming, deleting,
granting or changing them by hand, assigning runs to a mirrored schema or setting its budget answers **409
`connector_owned`**; only the connector writes there, until it is deleted. Deleting a connector removes in one
transaction the catalog it mirrored, its labels, derived grants, runs and unmatched list, and withdraws access;
Databricks is not touched. A delete while a sync of that connector runs answers **409 `busy`** (retry when it
finishes). Edit permissions and tags in Databricks.

**Workspace bindings stay manual.** An org admin binds the connector's catalog to AQ workspaces like any catalog. The
binding decides which workspaces can reach the catalog at all; inside it, the mirror's schema-level `browse` grants
decide which schemas a principal sees, and each per-object `read` opens its one object (and shows its schema's name).
A grant in a catalog the workspace is not bound to gives nothing there.

**The mirror only adds grants; it does not remove access AQ gives by other means.** Org admins see every
connector catalog's metadata whatever Databricks says, and so does anyone holding a grant on `org_default` (the
organization node) by hand: such a grant reaches every catalog, connector catalogs included. That is the org admin's
choice and is not refused; keep org-level grants to people who should see every mirrored schema. Hand grants on the
connector catalog itself are refused (above).

**Which hosts a connector may call.** An org admin can point a connector at any `https://` host, but the connector
can only send the client secret an operator provisioned as a reference (`env:CC_DBX_*` or a file in
`CC_CONNECTOR_SECRETS_DIR`). To pin connectors to Databricks, set `CC_CONNECTOR_ALLOWED_HOSTS` to comma-separated host
suffixes, each starting with `.` (for example `.azuredatabricks.net,.cloud.databricks.com`): create and update then
refuse any other host. Unset, any https host is accepted; set with no valid entry, none is. Connectors created before
the variable was set are not re-checked: update or re-create them.

## Known limits

- **Group membership can diverge.** AQ uses Databricks groups only to match a grant to a AQ group by object id; the
  members of that group are AQ's own (provisioned from the identity provider). Workspace-local edits to a Databricks
  group, or nested groups, are not reflected. Provision both sides from the same identity-provider groups.
- **Changing the host of a connector that has mirrored** churns the whole mirror: the next sync removes what the old
  workspace gave and adds what the new one gives (access withdrawn, then regranted).
- **Overlapping syncs.** The runner syncs one connector at a time, but a manual sync of another connector may overlap
  it. A manual sync of a connector that is already syncing answers 409 `busy`.
- **Large workspaces.** A sync makes a few requests per securable (list, permissions, tags), one after another: tens
  of thousands of securables take many minutes, may need a larger `sync_deadline_s`, or hit a budget (`too_large`).
- The runner lives in the dashboard process (run a single process); multi-replica leadership is a later release.
- Not mirrored: external locations, storage credentials, shares, connections, row-level data. Writing to Unity
  Catalog and data access through the mirror are out of scope.

## Live check list (run once a Databricks workspace exists)

The mirror has been tested against a fake Databricks only; the user has no workspace yet. Against a real workspace with
Unity Catalog and Entra provisioning, confirm each item and record the result:

1. OAuth M2M: the token exchange at `/oidc/v1/token` with scope `all-apis` works; a wrong secret gives status `error`
   (`auth_failed`).
2. **The exact Unity Catalog privileges and workspace role** the service principal needs so the list, `permissions`
   (each of catalog, schema, table, view, volume, function, registered model) and tag calls succeed, and what a
   principal with less sees (partial lists, 403 on permissions).
3. SCIM `Users`, `Groups` and `ServicePrincipals` return `externalId` (the Entra object id) and `active` for the
   attributes the connector requests; a missing `active` is treated as inactive.
4. A service principal's `applicationId` equals the `external_id` of the AQ service principal it should match.
5. The `models` list and its `registered_models` answer key, the `permissions/function/...` type for a registered
   model, and pagination (`next_page_token`) on a metastore with more than 1000 of a kind.
6. The `entity-tag-assignments/.../tags` endpoint: path, answer shape (`tag_assignments`, `tag_key`, `tag_value`), and
   its answer on a workspace without it (404 gives no labels).
7. Privilege spellings in real answers (`READ_VOLUME` and `READ VOLUME`, `ALL_PRIVILEGES`, `BROWSE`) against the
   mapping table, and table types (`VIEW`, `MATERIALIZED_VIEW`, `METRIC_VIEW`).
8. A user in an Entra group granted `SELECT` in Databricks sees the table in AQ (read) only when `USE CATALOG` and
   `USE SCHEMA` also hold; a revoke in Databricks removes the AQ grant at the next sync and moves the auth epoch.
9. A second sync with no change at the source writes nothing; Databricks returning 503 leaves the mirror untouched and
   marks the connector `stale`.
10. Sync time and request count on a workspace of realistic size, against the budgets and `sync_deadline_s`.
11. Group membership: how a workspace-local edit or a nested group in Databricks compares with AQ's members.
