Customer onboarding and delegated governance
============================================

Status: accepted direction; implementation is tracked below. A Claude integration
handoff follows implementation. This document describes the target as well as delivery
boundaries. A feature is not available merely because it is described here.

Decisions
---------

Core decisions belong in Rust. The Python service supplies authenticated database
facts, performs transactional persistence and handles HTTP. Python/Node SDKs handle
credentials, network transport, clocks, background scheduling and framework hooks.
They call the same Rust contract for domain rules. Dashboard components render
server verdicts; they do not independently decide connection freshness or
configuration drift. An unavailable/older native core must fail closed rather
than select a Python/JavaScript implementation of those rules.

cc-embed owns agent heartbeat validation, registration checks, freshness states,
configuration-version comparisons, instance admission/replay decisions, protocol
limits and application evaluation configuration validation/inheritance. SQL locks,
foreign keys and conditional upserts preserve atomicity around the Rust verdict.
Evaluation scoring continues through the existing cc-observe engine.

* Organization is the customer/tenant boundary and the logical governance root.
  Reuse cc_organizations; do not create another independent policy authority.
* Ownership hierarchy: organization -> department -> workspace -> application
  deployment -> registered agents. Each workspace has one owning department.
* Resource hierarchy: organization -> catalogs -> namespaces -> resources.
  Departments may own resource administration; workspaces receive bindings and
  principals receive grants. Ownership/membership never implies data access.
* Application registration currently represents one application/environment.
  Preserve its identifiers and service principal. A later logical application
  grouping must not merge production and development credentials.
* Shared resources have one owner and explicit cross-team grants. Do not copy
  resources into every department or automatically grant catalog access.
* One governing system can support organization, department and workspace policy.
  Department administration is delegated authority, not a new tenant or engine.
* Existing account administration is scoped to org_default. Do not advertise
  arbitrary multi-organization self-service until organization-aware sessions,
  identity directories, provisioning and scoped configuration are implemented.
* Bootstrap is administrator-assisted initially. Create the customer's identity
  and trust using existing account administration. A General department and a
  starter workspace remove unnecessary setup for small customers.

Identity and authorization
--------------------------

Humans authenticate through the configured human login/SSO path. Applications
authenticate as dedicated deployment service principals through federation or a
client credential. An SDK framework name or User-Agent is not an identity.
Agents sharing an application's credential are not separate security principals;
their configuration cannot grant access or relax application policy. Independent
agent trust boundaries require independent workload identities.

Roles and intended authority:

* Organization administrator: provision departments, delegate administrators,
  define mandatory policies and assign workspace ownership within their org.
* Department administrator: manage approved department settings and owned
  workspace administration, after an explicit delegation check. Does not obtain
  automatic access to stored content, secrets, or another department.
* Workspace administrator: manage members, applications and permitted defaults
  within that workspace. Cannot transfer its workspace to another department.
* Application owner: manage the assigned application and deployment setup within
  workspace policy; no general workspace administration.
* Auditor: inspect permitted decisions and configuration history; content
  permission is separate, as are secret issuance and write privileges.

Existing roles remain the authority until each new delegated role is implemented
in the existing authorization path and tested. Department metadata alone must
not add workspace memberships, catalog grants or administrative privileges.
No route may accept a tenant id as proof of membership. Use authenticated facts,
the existing scope guard, explicit org predicates and restrictive RLS together.

Workload credentials belong to deployment identities. Return original fallback
secrets once, store hashes, support overlap rotation and revocation, and keep
provider/judge secrets out of ordinary configuration. Federation trust and token
audiences must be verified live per supported platform before release claims.

Policy resolution contract
--------------------------

Resolve organization -> department -> workspace -> application -> agent.
Resolution must return the effective value, contributing versions, origin,
restriction/lock state and human-readable explanation. Rust remains the decision
authority for access and policy. Data stores supply facts, not extra allow rules.

Policy families have different composition rules:

* Mandatory prohibitions: any applicable deny wins.
* Allowed providers/tools/resources: intersection of explicit restrictions.
  An empty permitted set is deny-all, not inherit.
* Grants: explicit access, narrowed by bindings, policy and delegation chain.
* Privacy: strictest applicable level; content access remains separate.
* Defaults: closest permitted override; a default is not a mandatory rule.
* Evaluation permissions: an explicit parent denial cannot be relaxed below it.
  Optional default-Off is distinct from mandatory evaluation prohibition.
* Required metrics: union of obligations. Optional selections may be removed
  locally. Threshold combination depends on normalized score direction.
* Budgets: atomic counters at each applicable aggregate scope. A department cap
  is shared across its applications; it is not copied as a cap for each app.
* Retention and capture: use documented minimum/maximum semantics for each field;
  do not apply a generic minimum to every setting.

Before rollout, replace the current evaluation enabled boolean's overloaded
inheritance with a versioned representation of defaults, permissions and
requirements. Migrate existing false to an equivalent restriction so existing
configurations cannot become less restrictive. Do not introduce department
policy fields whose runtime consumers do not yet enforce them.

Data model and migrations
-------------------------

Add organization-owned cc_departments with immutable id/org, name, description,
status, version and audit attribution. Add a workspace->department mapping with
database-enforced same-organization references. Use a deterministic General
department for every existing organization; assign every unmapped workspace to
its own organization's General department. New workspace creation must assign a
department transactionally, including legacy API callers.

Migration invariants:

* No changes to existing workspace, application, principal, token or resource ids.
* No membership/grant changes from department backfill or workspace mapping.
* Cross-organization workspace/department pairs rejected by database constraints.
* A mapping transfer is org-admin-only, versioned, audited and invalidates cached
  policy. Preview the effective policy change before department rules enforce.
* General cannot be archived. Other departments cannot be archived while owning
  workspaces. Use archive rather than destructive cascading deletion.
* Migrations are additive/idempotent and run under existing schema locking.
  RLS inventory and tenant-denial tests cover every added table.
* Preserve old paths and response fields. Add department fields to API responses.
  Older clients need not supply a department; they are mapped to General.

Customer setup journey
----------------------

1. Organization administrator signs in. The page explains the current customer
   boundary and whether identity setup is complete; no anonymous tenant creation.
2. Select/create department. Offer General and a clear explanation of ownership.
3. Create a workspace: name and department first. Provision a private catalog and
   runs namespace when the administrator chooses the simple path; existing
   catalog bindings, explicit grants and placement are visible under Advanced.
   Provision resources and admin grants atomically and idempotently.
4. Set privacy and mandatory policy before issuing workload credentials.
5. Invite/map administrators and members. Preview group-derived permissions.
6. Connect the first application through the separate application journey.

Application journey
--------------------

1. Application name, environment, owner, and integration mode (proxy/embedded/both).
2. Choose an existing permitted connection profile; show profile scope and
   effective restrictions. Do not hardcode Codex as an embedded framework.
3. Select federation or fallback credential. Use structured forms for provider,
   issuer, audience and subject; show cloud setup instructions and status.
4. Grant explicit resource access. Workspace membership alone is insufficient.
   Display a preview and prevent an administrator granting beyond their authority.
5. Set capture/privacy and optional evaluation metrics, sampling and budget.
   Show inherited/locked settings, unsupported adapters and evidence requirements.
6. Generate setup for selected language/framework and mode. Separate our token
   exchange from provider API keys. SDKs use identity-bound configuration.
7. Verify the first run and show precise failures and next actions.

Settings and setup state are resumable across refreshes. Persist nonsecret
configuration only. Never persist an issued secret in browser storage or the
onboarding draft. Show unsaved-change warnings. Changing selected workspace or
application cancels obsolete requests so a late response cannot expose or save
another selection's settings.

Information architecture
-------------------------

Account: organization setup, departments, people/groups, identity, shared catalog
administration and audit. Workspace: Applications, Resources, Governance,
Evaluations and Operations. Applications have connection/setup and configuration
views. Keep JSON editors as an advanced escape hatch. Installation operators
manage deployment infrastructure separately from customer administration.

Verification contract
----------------------

Statuses are not_configured, ready_to_test, verified, failed, stale, unavailable,
and not_applicable. Each result carries timestamp, checked configuration version,
evidence reference and a fixed reason code. A configuration change invalidates
only checks dependent on that configuration.

Verify identity, resource authorization, execution capture, failure capture,
tool/MCP interactions, selected evaluation execution and telemetry pipeline
health separately. A recorded run proves attribution only. Registration does
not prove authentication; successful authentication does not prove authorization;
a returned response does not prove task success. Missing evidence is unavailable,
never verified. Prefer passive checks of customer runs. Optional synthetic checks
must disclose provider calls/costs and require an explicit action.

Evaluation and CapMesh
-----------------------

Reuse cc-observe::eval and the application evaluation endpoint. Native rubrics
must identify their own implementation and version instead of claiming vendor
metric equivalence. Preserve scored/unscored reason codes and configuration
attribution. Explicit submissions and scheduled production evaluation are separate
capabilities. Judge permission is independent of evaluation activation.

CapMesh is an optional discovery/registration integration. Its disconnected
adapter remains unavailable. Discovery returns only capabilities the caller may
use; AgentQila still authorizes direct execution. Integration enablement,
registration approvals and evaluation enablement must be separate controls.
Claude's role after our implementation is integration only, not finishing the
design, implementation or tests on our behalf.

Delivery and acceptance
------------------------

A. Department foundation: schema, backfill, explicit mapping, same-org rejection,
   versioned writes, audit and RLS. Existing authorization remains unchanged.
B. Guided customer setup: simple workspace provisioning, department selection,
   resource grants and resumable application setup; no JSON needed on happy path.
C. Delegated governance: existing authorization engine gains department facts,
   permission checks and typed policy resolution; preview/move validation and
   cache invalidation across proxy and embedded enforcement.
D. Tenant configuration: remove install-wide customer profile/judge coupling;
   isolate secret references and trust settings, with migration/readback tests.
E. Verification/reporting: independent checks with evidence and stale versions;
   department cost/reporting and atomic aggregate budget enforcement.
F. Enterprise integration: live Entra/IAM/Databricks and CapMesh integration tests,
   deployment/migration runbook, rollback and Claude integration handoff.

Required acceptance cases include cross-org denial, non-admin write denial,
foreign department mapping denial, no grant expansion during migration, stale
version conflicts, repeated-bootstrap idempotency, disabled identity revocation,
department transfer restriction preview, inherited-policy explanation, missing
metric evidence, committed spend reservations, and both proxy/embedded parity.

Release gate: no feature is labelled verified based on mocks alone; unsupported
delegation or policy types are not exposed as functional controls. Integration
handoff lists exact implemented slices, reproducible commands, migration impacts,
unverified external paths and remaining work. No automatic deployment or remote
push is implied by this design.

Initial implementation
----------------------

Branch: feat/customer-onboarding. Delivered in the initial build:

* Department records, default General backfill, same-organization foreign keys,
  optimistic ownership/lifecycle changes, audit and tenant-table classification.
* Account > Departments & setup creates a private catalog, Runs namespace,
  workspace binding, administrator membership and explicit administrator read
  grant atomically. A request identifier prevents duplicate provisioning on retry.
  The browser remembers only the pending setup payload/identifier in session storage.
* Connect > Applications separates application setup from profile routing. It
  records proxy/embedded intent, lists actual installation profiles, accepts
  structured federation mappings, shows explicit resource access and supports an
  account-administrator action to grant application read access to workspace runs.
* Application and agent metric selection displays inherited requirements.
  Existing monotonic configuration rules remain authoritative. Independently
  unverified runtime checks are labelled rather than inferred from registration.

This completes the ownership foundation and initial guided setup. C through F
remain implementation/integration work: department delegation and typed policy
enforcement, tenant-scoped profiles and judge configuration, evidence-backed
verification history, aggregate budgets and live enterprise validation. Current
administration remains scoped to org_default. No department administrator role or
department policy enforcement is exposed by this build.

The following agent status build adds credential-bound Python/Node connect and
30-second heartbeat reporting, bounded instance storage with RLS, and a workspace
Agents roster showing contact, retrieved configuration versions and SDK telemetry
health. Named agents are reported separately from the application runtime. This
does not replace independent run, evaluation, authorization or pipeline checks.

Migration and rollback
-----------------------

Take the normal PostgreSQL backup before upgrade. Catalog startup migration adds
cc_departments, cc_workspace_departments, cc_onboarding_requests and the
integration_mode application column. Existing application rows default to both;
existing workspace permissions and run attribution are unchanged. Existing
workspaces join their own organization's General department. Repeated startup is
idempotent. The backfill takes normal DDL locks; schedule the upgrade accordingly.

Verify the department listing, existing workspace grants, new workspace setup,
application access checks and restrictive RLS inventory before reopening traffic.
Use the scratch PostgreSQL suites test_departments_pg.py, test_applications_pg.py,
test_application_runtime_pg.py and test_workspace_api_pg.py for regression checks.
They require CC_TEST_POSTGRES_DSN pointing to a scratch-capable PostgreSQL server;
never supply a production database for testing.

Rollback application code while retaining the additive schema and ownership
records. Do not drop newly created workspaces, catalogs or grants: customers may
already have written data. The old version ignores the new ownership metadata;
department policy enforcement must therefore remain unavailable until a later
release includes its own downgrade/security gate.

Department evaluation policy implementation
-------------------------------------------

Branch: feat/delegated-customer-governance. This slice adds account-administrator
managed, versioned department evaluation policy. Department administrator
delegation and customer-owned client/judge profiles remain pending; this branch
name does not imply those capabilities are implemented.

Policy schema version 1 separates optional defaults (enabled and sampling rate),
permissions (evaluation/judge prohibitions and a maximum sampling rate), and
required metrics with minimum thresholds. Requirements apply when evaluation is
enabled; selecting metrics does not force execution or manufacture missing
evidence. Permission true does not opt in to evaluation or content sharing.
Existing workspace/application false values retain their mandatory-deny semantics.
Rust validates and resolves the policy. Python handles persistence and transport.
Only these supported fields are accepted; department budget fields are rejected
until atomic aggregate counters exist. Judge content still requires the existing
workspace opt-in and privacy/client permission checks.

Application detail, runtime configuration, evaluation execution, run snapshots
and the agent roster use the same resolver. Responses identify the department,
mapping version and policy version; run snapshots retain that attribution.
Policy updates and ownership transfers advance the workspace configuration
generation, so heartbeat status can detect configurations retrieved earlier.
Heartbeat status does not attest that an SDK has applied returned settings.
Runtime policy changes apply on the next server-side resolution; embedded agents
must refresh configuration to retrieve new defaults. Previously fetched local
settings are not remotely revoked by this feature.

The account dashboard exposes structured policy controls and previews workspace
move effects for applications and their registered agents. Preview is advisory;
ownership writes retain optimistic mapping concurrency checks. External clients
can still use the existing ownership API without a preview.
Dashboard writes also include the previewed target policy version; a changed
target policy returns a conflict and requires another preview.

Migration adds policy, policy_version and updated_by_policy columns on
cc_departments without adding grants or changing existing configuration values.
General starts with an empty policy. Older code ignores these enforcement rules:
do not downgrade while relying on department restrictions. First pause affected
workloads and explicitly reproduce those restrictions in the old configuration
paths, or retain this version. A backup alone does not preserve enforcement.

Integration pickup (Claude)
~~~~~~~~~~~~~~~~~~~~~~~~~~

Integrate the branch as an implementation change; no remote push or deployment
was performed by the build. Rebuild/install the Python extension with
``.venv/Scripts/python.exe python/dev_build_core.py`` and the Node addon with
``node scripts/build-native.js`` from sdk/nodejs. Restart existing proxy/control
and SDK processes: already-loaded native modules keep their previous code.
The compiled dashboard bundle is included. Normal catalog startup performs the
additive column migration under existing schema management.

Validate with ``cargo test -p cc-embed --lib``, Python's test_applications.py,
test_application_eval.py and test_embedded_core.py, and Node's embedded.test.js
and embedded-conformance.test.js. On a scratch PostgreSQL server, run
test_departments_pg.py, test_applications_pg.py, test_application_runtime_pg.py,
test_agent_presence_pg.py and the workspace route / RLS inventory checks.
Department tests include version conflicts, access denial, preview parity,
preserved resource grants and a concurrent ownership/policy lock-order check.

For live integration, create two departments with different restrictions, move
a workspace after preview, and verify an authenticated embedded agent retrieves
the new settings. Confirm its prior heartbeat generation becomes stale; refresh
configuration and check the version is current. Verify an evaluation request
remains disabled under a department prohibition and an allowed evaluation keeps
required metrics and thresholds. Confirm the proxy's server-side attribution
uses the same department version. These live deployment checks remain unverified.
Department role delegation, customer-specific connection profiles / judge
secrets, aggregate department budgets and enterprise federation are not assigned
to Claude as unfinished implementation by this handoff.
