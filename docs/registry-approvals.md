# Registry approvals: who may, what the rules require, where the queue lives

Status: first half of slice 8 (2026-11-06). The decision layer, the backend interface with an in-memory fake, and the
Approvals page are built. The CapMesh tables and the live engine binding wait for CapMesh slice 6 and are listed under
"To do for slice 9".

Plan: `docs/superpowers/plans/2026-11-05-capmesh-rust-and-approvals.md` (part B), decisions D1, D2, D26-D34.

## The split

| Question | Answered by | Where |
|---|---|---|
| May this person submit, approve, revoke or manage rules **at this scope**? | The policy engine (`decide`) | `crates/cc-catalog/src/registry.rs`, called through `python/context_compiler/registry_authz.py` |
| What do the rules **require** (how many approvals, which stage, separation of duties, two-key, delegation window, the explanation text)? | The approvals engine (CapMesh) | behind `ApprovalsBackend` (`python/context_compiler/approvals_backend.py`) |
| What does the person **see and press**? | The dashboard | `GET/POST /api/approvals*` (`approvals_api.py`) and the Approvals page |

The dashboard never decides. Each route asks `registry_authz` first and only then calls the backend; the page shows the
server's verdict (`can`, with a plain reason) for every button. A viewer, or an operator without the grant, gets a 403
before the backend is touched and no audit row is written.

## What `decide` answers

Actions (registered in `crates/cc-catalog/src/actions.rs`): `registry.submit`, `registry.approve`, `registry.revoke`,
`registry.manage_rules`, and `registry.approve_cross_org`. The generic `decide` refuses all of them
(`registry_engine_required`) so a Manage grant can never stand in for an approver grant; only `registry::handle` decides them.

- **Hierarchy.** An allow grant of the action must reach the scope: asset, namespace, catalog, organization (a grant on a
  node covers everything below it, never above). The org `admin` role holds all four actions in its own organization
  without a grant. Group grants count (the actor's groups come from the session).
- **Deny wins.** A deny grant anywhere on the lineage beats every allow, including the admin role. Narrowest outward only
  decides which allow is reported as the source (`source_scope`, `via`).
- **Environment (D2).** A grant may carry `environments` (`dev`, `staging`, `prod`). The request names the asset's
  `environment`. A conditioned allow applies only when the request names a listed environment (no environment named: it
  does not apply, fail closed); a conditioned deny applies unless the request names an environment outside its list. A
  caller bound to an environment (`actor.environment`, for example a staging service) cannot act on an asset of another
  environment (`environment_mismatch`), whatever it holds.
  *Decision:* the existing grant model (`Grant { scope, privilege }`, `deny_unknown_fields`) has no condition slot and is
  used by every gateway, so it is left untouched. The condition lives on the new registry grant (`RegGrant`), a new, versioned
  (`"v": 1`) request type of the registry module: no change to the snapshot format or to any existing contract.
- **Cross-organization is never one key.** The scope's organization is read from the hierarchy (the last element of its
  lineage), not from the request. An actor of another organization is refused: `cross_org_requires_two_key` for approve,
  `other_org` for the rest. `registry.approve_cross_org` takes two keys, `{org, scope, actor}` each: both organizations must
  have an approver who holds `registry.approve` in that organization, and the two must be different people. It answers
  `missing`, the organizations whose key is absent (`org_two`, say), plus a row per key.
- **Separation of duties is not decided here.** The submitter and the owner may not approve their own request: that is the
  approvals engine's rule (Q5). `decide` only answers "may this principal approve at this scope".
- **Approver candidates.** `approver_candidates(scope, facts)` lists, narrowest level first, the groups and principals that
  hold `registry.approve` at the scope (environment-filtered, denied holders removed), the org admins, and the members of
  each group. `default_level` is the first level with someone in it (the plan's "namespace owners, then catalog admins, then
  org admins"). This is the source of the engine's `approver_groups_by_org` and `group_members`.
- **Local mode.** One person: the role ceiling decides (operator may submit; only admin approves, revokes, manages rules).
- **Fail closed.** An unknown scope, action or environment, a core without the contract (`unsupported_core`), an engine
  error: all denials. Under `CC_CORE_STRICT=1` an old core refuses to import `registry_authz`.

## The identity-mapping rule

The approvals engine trusts the organization, groups and group memberships it is given. AgentQila is the one that
supplies them, and only from what it authenticated:

1. The actor is `registry_authz.actor_for(request.state.user, extras)`: `sub` and `role` from the verified session,
   `org` and `groups` from the server's own stores (`FactsProvider.actor_extras`).
2. Nothing in a request body, query or header can set the organization, groups or role. A body that claims them is ignored
   (tested). A principal has no organization of its own yet, so it is the default organization's.
3. The scope's organization comes from the hierarchy, and approver groups and members come from `approver_candidates`,
   which reads our grants and group tables. The engine is never asked to look anything up itself.
4. A request of another organization is invisible: the list omits it and a direct read answers 404.

## The queue

`/approvals` (capability `ui:approvals`, default on, `docs/capabilities.md`). Views: pending for me (open and approvable
by me), mine, all. Status chips, a filter box, the engine's plain-English explanation, the full history, the two-key state of
a cross-organization request, and Approve, Reject, Request changes, Comment, Delegate, Withdraw, Revoke. Each opens a
confirmation that requires a reason; a button the server did not allow is disabled with the reason beside it. While the
backend is the stub the page says "No approvals backend connected" (data-capture register entry `approvals.backend`).

Routes: `GET /api/approvals`, `GET /api/approvals/{id}` (`read`), `POST /api/approvals/{id}/{action}` (`write`; the
ceiling only, the real gate is `registry_authz`). Every change writes its audit row first and strictly (nothing changes if the
row cannot be written; 503). Each change carries `expected_version`; a stale one is 409 `stale_request`.

## To do for slice 9 (CapMesh slice 6 is the dependency)

1. **Tables.** Create the approval tables in our Postgres from CapMesh slice 6's `docs/POSTGRES.md`
   (`approval_requests`, `approval_events` append-only, `approval_decisions`, `approval_rulesets`, `approval_workflows`,
   `approval_delegations`), each with `org_id` and row-level security like the registry tables (D10). Add them to `rls.py`
   TENANCY and run the RLS inventory test. None exist yet; this slice created no tables.
2. **Registry grants.** Add the table for `RegGrant` rows (holder, holder kind, action, scope, effect, environments),
   an admin surface to edit them under `grants.manage`, and have `DbFacts.facts()` read them (today it returns none, so only
   org admins can act) and the org admins and group members.
3. **Backend binding.** Implement `RemoteCapMeshBackend` (CapMesh REST) and an embedded variant that calls the engine's JSON
   interface. Per request pass the org, the approver groups by org and the group members from `approver_candidates`, never
   from the caller. Map the engine's explanation and event shapes onto the row the page reads (`name`, `kind`, `scope`,
   `org`, `environment`, `submitter`, `status`, `version`, `explain`, `events`, `keys`).
4. **Two-key flow.** For a cross-organization request, each organization's approver is checked with `may_approve_cross_org`
   (both keys, distinct people) before the engine records the second key; wire the engine's `two-key` workflow (C4).
5. **Submit and revoke surfaces.** `registry.submit` is decided but no route submits yet (registration enters through
   CapMesh's `POST /v1/approvals`); `registry.manage_rules` needs the rules and workflows editor.
6. **Environment tag on assets.** D2's tag on catalog assets and namespaces is not stored yet: the request currently carries the
   `environment` the backend reports. Store it on the asset and read it into the request.
