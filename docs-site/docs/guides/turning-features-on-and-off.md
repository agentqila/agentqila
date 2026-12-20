# Turning features on and off

Every optional part of AgentQila is one row of the [Feature map](../reference/features.md). An administrator can switch
a row on or off from **Admin console > Features** (group *Platform settings*), or from the command line. Nothing changes
until you use a switch: a fresh install behaves exactly as it did before.

The core parts (compression, runs and traces, cost, the audit record, the guards) are not switches. They are shown as
*Always on* and cannot be turned off from here.

## The Features page

Rows are grouped by pillar (Observability, Evaluation, Governance and so on). Each row shows:

- a **state chip**: On, Off, Killed, Needs *something*, Always on, or why it is not available here;
- a **switch**, and for a running feature that can be stopped at once, a **Kill switch** button;
- what the feature does when on, when off, and what it costs;
- the plain-words reason it is off ("Needs Workspaces in local mode, which is off"), and a link to the page that owns it
  when the switch lives somewhere else (data capture, gateways, connectors, telemetry export);
- a **Risky** tag on features that spend money or change who may do what.

Click a switch and a **preview** opens before anything changes. It lists what else turns on (a prerequisite the feature
needs), what will stop working (the features that depend on this one), what it costs, and anything that blocks the
change. Confirm to apply it. A blocked change shows why and cannot be confirmed.

**Settings behind the features, and switches other pages own** (at the foot of the page) keeps the value settings
(token lifetime, CORS origins, the clarity judge) and the links to the pages that own the rest.

## Scopes: install, organization, workspace

On a shared install the page has a **Switch for** picker with three levels. A lower level can only narrow what the level
above allows: a feature that is off for the install cannot be turned on for one workspace, and a workspace cannot turn
on what its organization switched off. A local install has one level, the install.

- At the **install** level a feature that has a setting (for example `CC_ANOMALY`) is switched by writing that setting
  through the same settings store as the Configuration page, so environment locks and the *takes effect at once* or
  *after a restart* labels still apply.
- At the **organization** and **workspace** levels the page records a narrowing, and the feature reads as off for that scope
  in the Feature map state.

!!! note "What is enforced today"
    The install-level switches are fully live: the feature's own setting decides it, as it always did. Organization and
    workspace narrowings are recorded and reported by the Feature map state and shown here; the individual feature routes do
    not yet refuse a request because of them.

## Locked by the environment

A setting that an environment variable controls shows **Locked by environment** and its switch is disabled, with the
variable named. Change it where the variable is set. A variable that sets a ceiling (for example `CC_ANOMALY=off`) still
lets you turn the feature off, but refuses to turn it on.

## Risky features and the second approver

Turning on a feature marked **Risky** (judges, evaluation judging, workspace token enforcement, anything that spends money
or changes enforcement) asks for care:

- On a **local, single-user install** the preview and its confirmation are the approval.
- On a **shared install** it needs a **second administrator**. Your request waits under *Requests*, nothing changes, and
  a different administrator approves or rejects it there. You cannot approve your own request; you can cancel it.
- **Turning a feature off never needs approval.** An emergency can only turn things off.

An install with exactly one administrator cannot meet that rule. The owner can opt in to a self-approval by setting
`CC_FEATURES_SOLO_APPROVAL=1` in the environment of the dashboard. It is off by default, it applies only while there is
one active administrator, and every use is recorded in the audit log as `SELF-APPROVED` and marked on the request. It is an
environment variable on purpose: the page it relaxes cannot switch it.

## Kill switch

**Kill switch** stops a running feature at once and is never held for approval. For a feature with its own kill setting
(judges use `CC_JUDGES_KILL`) it sets that; for the others it turns the feature off. It acts on the whole install.
Bringing a killed risky feature back is an ordinary turn-on and needs the approval above.

## Audit

Every change writes its audit row **first**, with who, what, the level and the before state, and is **not applied** if that
row cannot be written. The actions are `feature.set`, `feature.kill`, `feature.request`, `feature.approve`,
`feature.reject` and `feature.cancel`. The page links to the audit trail.

## From the command line

```bash
agentqila features plan workspace_token_enforcement
agentqila features plan local_workspaces:off
agentqila features enable incident_detector --yes
agentqila features disable incident_detector --yes
```

`plan` prints the same preview as the page. `enable` and `disable` are a dry run until you add `--yes`; applying writes the
audit row first and stops if it fails. A risky switch on a shared install is refused here: use the page, where a second
administrator can approve it.

## Who can use it

The routes need the `config` permission (administrators). In the role editor the capability is
**Switch features on and off** (`features.manage`), held by the Admin role.

## What a narrowing does to requests

An organization, workspace or install narrowing is **enforced**, not just recorded:

- A request to a route the feature owns, from a caller in that scope, is refused with HTTP **403** and code
  `feature_disabled_for_scope`. The body names the feature (`feature`, `name`), the level (`install`, `org` or `workspace`),
  the `reason` (`disabled_by_scope`, `disabled_by_install`, or `needs:<feature>` when a prerequisite was switched off), a plain
  `why`, and `see`.
- To see why, call `GET /api/features/state`: each row has `enabled`, `reason` and `why` for **your** workspace and
  organization. The Features page shows the same for the scope picked at the top.
- The page, the palette and the sidebar hide the pages the scope switched off (Modern and Classic). If the state cannot be read
  they show everything and the server still refuses.
- Never refused: the Features routes themselves, core pages and safety controls (they are not switchable), and any route no
  feature owns. An administrator can always reach the page to lift a narrowing.
- **Timing.** A switch or kill takes effect on the next request in the dashboard process that made it, and within 5 seconds in
  any other process (a short cache). If the narrowing store cannot be read, the feature stays as the install says and the read
  is retried after 2 seconds.

**Not yet covered:** the proxy and the embedded library do not read narrowings, so runtime effects there (judge execution
inside the proxy, shadow compression, connector delivery) still follow the install's settings only. Org and workspace switches
reach them through the dashboard routes that configure and run them. Solo approval counts the dashboard's local administrator
accounts; SSO-only administrators are not counted.
